"""scripts/gap/import_release.sh: the ADR-0009 §4 release import.

Runs the real script from the fork checkout on throwaway repositories (upstream, signed
bundles, a bare GitLab stand-in, a fork clone). Expected trees, ledger and commit messages
are computed independently and compared exactly. The worlds are built once and copied per
test. Their bundles hold a stand-in for the release's bootstrap; the first import below takes
a bundle that the real one accepts, with the pinned Task archive.
"""

from __future__ import annotations

import copy
import functools
import hashlib
import io
import os
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

import pytest
from scripts.gap import release

from tests.helpers_airgap import (
    REPO,
    copy_repo_files,
    gap_release_anchor,
    gap_release_key,
    reference_docs_member,
    release_anchor,
    release_key,
    sha256_bytes,
    sign_sums,
)
from tests.helpers_task_artifact import copy_task_tools, task_manifest, task_members

SCRIPT = "scripts/gap/import_release.sh"
SHIPPED = (SCRIPT, "scripts/airgap/common.sh", "scripts/airgap/env_file.py", "scripts/airgap/release_facts.py",
           "scripts/airgap/collection-policy.env")
TOOLS = ("git", "openssl", "sha256sum", "tar", "awk", "sed", "sh")
PATH = os.pathsep.join(dict.fromkeys([*(str(Path(shutil.which(t) or "/usr/bin/x").parent) for t in (*TOOLS, "python3")),
                                      "/usr/bin", "/bin"]))
RUN_DATE = "1800000000 +0000"
TITLE = "# Gap patches\n\nFree text before the first section stays.\n"
STANZA = "- name: x\n  a: 1\n  b: 2\n  c: 3\n"
SIGNERS = {"upstream": (release_key, release_anchor), "gap": (gap_release_key, gap_release_anchor)}
# The import only starts it, in the unpacked bundle, and reads its exit code.
BOOTSTRAP = b"""#!/bin/sh
[ "$AIRGAP_WORKSPACE" = release ] && [ -f repo.bundle ] || { echo "FAIL: not started as the import starts it"; exit 1; }
: > bootstrapped
"""


# First on the script's PATH. What the release reader says of an unpacked bundle depends on the bundle, the anchors
# and the reader alone, so runs in which all of these have the same bytes ask it once: the first such run of the
# process asks the real one, the others get its words and its exit code. Everything else starts the real shell.
SH_ASKS_THE_READER_ONCE = """#!/bin/sh
case "${1:-} ${2:-}" in
"-c "*"check_manifest_chain "* | "-c "*"release_fact "*) ;;
*) exec /bin/sh "$@" ;;
esac
kept="$KEPT_ANSWERS/${2##*&& }"
if [ ! -f "$kept.rc" ]; then
    rc=0
    /bin/sh "$@" > "$kept.out" 2> "$kept.err" || rc=$?
    echo "$rc" > "$kept.rc"
fi
[ ! -s "$kept.out" ] || cat "$kept.out"
[ ! -s "$kept.err" ] || cat "$kept.err" >&2
read -r rc < "$kept.rc"
exit "$rc"
"""


@functools.cache
def _kept_answers() -> tempfile.TemporaryDirectory[str]:
    made = tempfile.TemporaryDirectory(prefix="import-reader-")
    shell = Path(made.name) / "bin" / "sh"
    shell.parent.mkdir()
    shell.write_text(SH_ASKS_THE_READER_ONCE, encoding="utf-8")
    shell.chmod(0o755)
    return made


def lines(prefix: str, count: int) -> str:
    return "".join(f"{prefix} {n}\n" for n in range(1, count + 1))


def with_line(text: str, number: int, new: str) -> str:
    rows = text.splitlines(keepends=True)
    rows[number - 1] = new + "\n"
    return "".join(rows)


class World:
    """Upstream, signed bundles, the GitLab stand-in and the fork clone."""

    r2 = tip = output = ""  # what a prepared world adds: its next release, that import's tip and what it printed

    def __init__(self, root: Path):
        self._places(root)
        self.clock = 1700000000
        for made in (self.anchor.parent, root / "home", root / "tmp", self.bundles, self.up):
            made.mkdir(parents=True)
        shutil.copy(release_anchor(), self.anchor)
        shutil.copy(os.environ["GIT_CONFIG_SYSTEM"], root / "home" / ".gitconfig")
        self.git(self.up, "init", "-q", "-b", "main")
        copy_repo_files(self.up, *SHIPPED)
        self.r1 = self.release({
            "README.md": lines("readme", 10), "src/app.py": lines("app", 20),
            "lib/data.txt": lines("data", 5), "s.yaml": "title: base\n" + STANZA * 3,
            "airgap.env.example": "INTERNAL_REGISTRY=example\n",
            "docs/release-notes.md": "# Release notes\n",
        }, "Release 1")

    def _places(self, root: Path) -> None:
        self.root, self.anchor = root, root / "trust" / "anchor.pub"
        self.up, self.bare, self.fork = root / "upstream", root / "gitlab.git", root / "fork clone"
        self.bundles, self.releases = root / "bundles dir", root / "releases dir"

    def copy(self, root: Path) -> World:
        """The same world in another place, sharing nothing."""
        shutil.copytree(self.root, root, symlinks=True)
        other = copy.copy(self)
        other._places(root)
        other.git(other.fork, "remote", "set-url", "origin", str(other.bare))
        return other

    # -- plumbing --------------------------------------------------------
    def env(self, date: str | None = None) -> dict[str, str]:
        if date is None:
            self.clock += 60
            date = f"{self.clock} +0000"
        return {"PATH": PATH, "HOME": str(self.root / "home"), "TMPDIR": str(self.root / "tmp"),
                "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(self.root / "home" / ".gitconfig"),
                "GIT_AUTHOR_NAME": "Gap Maintainer", "GIT_AUTHOR_EMAIL": "gap@example.invalid",
                "GIT_COMMITTER_NAME": "Gap Maintainer", "GIT_COMMITTER_EMAIL": "gap@example.invalid",
                "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}

    def git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=cwd, env={**self.env(), "GIT_TEMPLATE_DIR": ""}, check=True,
                              capture_output=True, text=True).stdout

    def raw(self, cwd: Path, *args: str) -> bytes:
        return subprocess.run(["git", *args], cwd=cwd, env=self.env(), check=True, capture_output=True).stdout

    def commit(self, repo: Path, edits: dict[str, str | None], message: str) -> str:
        for relative, content in edits.items():
            path = repo / relative
            if content is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
        self.git(repo, "add", "-A")
        subprocess.run(["git", "commit", "-q", "--cleanup=verbatim", "-F", "-"], cwd=repo, env=self.env(),
                       input=message.encode(), check=True, capture_output=True)
        return self.git(repo, "rev-parse", "HEAD").strip()

    # -- upstream releases -------------------------------------------------
    def release(self, edits: dict[str, str | None], message: str, **bundle) -> str:
        sha = self.commit(self.up, edits, message)
        self.bundle(sha, **bundle)
        return sha

    def bundle(self, name_sha: str, *, signer: str = "upstream", tamper=None, append=None,
               origin: str = "upstream", complete: bool = False) -> None:
        """A signed tarball whose repo.bundle HEAD is upstream HEAD, whose MANIFEST and file
        name say name_sha and whose MANIFEST declares `origin`. A complete one holds every
        member the real bootstrap.sh asks for."""
        key, anchor = SIGNERS[signer]
        stage = self.root / "stage"
        stage.mkdir()
        self.git(self.up, "bundle", "create", "-q", str(stage / "repo.bundle"), "HEAD", "main")
        files = {
            "bootstrap.sh": BOOTSTRAP, "repo.bundle": (stage / "repo.bundle").read_bytes(),
            "MANIFEST.txt": f"sha: {name_sha}\n{task_manifest() if complete else ''}origin: {origin}\n".encode(),
            "sbom.json": b'{"images": []}\n', "sneakernet-signing.pub": anchor().read_bytes(),
        }
        if complete:
            files |= {
                "bootstrap.sh": (REPO / "scripts/airgap/bootstrap.sh").read_bytes(), **task_members(),
                "reference-docs.tar.gz": reference_docs_member(),
                "qdrant-image.tar": b"qdrant", "openobserve-image.tar": b"openobserve", "otelcol-image.tar": b"otelcol",
                f"app-ingest-{name_sha}.tar": b"ingest", f"app-agent-{name_sha}.tar": b"agent",
                "PACKING_RECORD.txt": b"record\n", "THIRD-PARTY-NOTICES.txt": b"notices\n",
            }
        for name, content in files.items():
            (stage / name).write_bytes(content)
        (stage / "SHA256SUMS").write_text("".join(f"{sha256_bytes(c)}  {n}\n" for n, c in files.items()))
        sign_sums(stage, key())
        if tamper:
            tamper(stage)
        tarball = self.bundles / f"qdrant-pdf-rag-{name_sha}.tar"
        subprocess.run(["tar", "-cf", str(tarball), "-C", str(stage), *files, "SHA256SUMS", "SHA256SUMS.sig"],
                       check=True, capture_output=True)
        if append:  # Members the signature does not cover.
            with tarfile.open(tarball, "a") as archive:
                for info, data in append(self):
                    archive.addfile(info, data)
        Path(f"{tarball}.sha256").write_text(f"{sha256_bytes(tarball.read_bytes())}  {tarball.name}\n")
        shutil.rmtree(stage)

    # -- the fork --------------------------------------------------------
    def create_fork(self, release: str) -> None:
        """ADR-0009 §4 fork creation: push the release history, then commit
        the site layer with the Upstream-Release trailer."""
        self.git(self.root, "init", "-q", "--bare", "-b", "main", str(self.bare))
        self.git(self.up, "push", "-q", str(self.bare), f"{release}:refs/heads/main")
        self.git(self.root, "clone", "-q", str(self.bare), str(self.fork))
        self.commit(self.fork, {"gap/README.md": "Gap entry point\n", "gap/patches.md": TITLE},
                    f"Create the gap fork\n\nUpstream-Release: {release}\n")
        self.git(self.fork, "push", "-q", "origin", "main")

    def patch(self, issue: int, edits: dict[str, str | None], message: str, free_text: str = "") -> str:
        """One gap patch commit, then its ledger section in a second commit."""
        sha = self.commit(self.fork, edits, message)
        ledger = self.fork / "gap/patches.md"
        section = f"## GL#{issue} {sha}\n" + "".join(f"- path: {p}\n" for p in edits) + free_text
        ledger.write_text(ledger.read_text(encoding="utf-8") + section, encoding="utf-8")
        self.commit(self.fork, {}, f"Ledger GL#{issue}")
        self.git(self.fork, "push", "-q", "origin", "main")
        return sha

    def stray(self, edits: dict[str, str | None]) -> str:
        sha = self.commit(self.fork, edits, "An unledgered change to an upstream-owned path")
        self.git(self.fork, "push", "-q", "origin", "main")
        return sha

    def read(self, relative: str) -> str:
        return (self.fork / relative).read_text(encoding="utf-8")

    def up_text(self, relative: str) -> str:
        return (self.up / relative).read_text(encoding="utf-8")

    # -- running the script ----------------------------------------------
    def run(self, sha: str, *, path_prefix: str = "", extra: dict[str, str | None] | None = None):
        env = self.env(RUN_DATE)
        env.update(SHA=sha, BUNDLE=str(self.bundles / f"qdrant-pdf-rag-{sha}.tar"),
                   SNEAKERNET_TRUSTED_PUB=str(self.anchor), FORK=str(self.fork), R=str(self.releases / sha))
        if path_prefix:
            env["PATH"] = path_prefix + os.pathsep + env["PATH"]
        # (What tests/specs/gap_import_conformance.py hands its recorder, CONF_*, says nothing to the reader.)
        given = sorted((name, value) for name, value in (extra or {}).items() if not name.startswith("CONF_"))
        asked = [repr(given).encode()] + [path.read_bytes() for path in (
            Path(env["BUNDLE"]), self.anchor, *(self.fork / name for name in SHIPPED[1:])) if path.is_file()]
        kept = Path(_kept_answers().name)
        answers = kept / hashlib.sha256(b"".join(sha256_bytes(part).encode() for part in asked)).hexdigest()
        answers.mkdir(exist_ok=True)
        env.update(PATH=f"{kept / 'bin'}{os.pathsep}{env['PATH']}", KEPT_ANSWERS=str(answers))
        for name, value in (extra or {}).items():
            if value is None:
                env.pop(name, None)
            else:
                env[name] = value
        return subprocess.run(["/bin/sh", str(self.fork / SCRIPT)], cwd=self.root, env=env, capture_output=True,
                              text=True, check=False, start_new_session=True, timeout=600)

    def refs(self, repo: Path, *, stash: bool = True) -> str:
        listed = self.git(repo, "for-each-ref", "--format=%(refname) %(objectname)")
        return listed if stash else "".join(r for r in listed.splitlines(keepends=True)
                                            if not r.startswith("refs/stash "))

    def tree(self, rev: str) -> dict[bytes, bytes]:
        """Blob ids by path outside the site layer."""
        entries = {}
        for entry in self.raw(self.fork, "ls-tree", "-r", "-z", rev).split(b"\0"):
            if entry:
                meta, path = entry.split(b"\t", 1)
                if not (path.startswith((b"gap/", b".gitlab/"))):
                    entries[path] = meta.split()[2]
        return entries

    def drift(self, release: str, rev: str) -> set[str]:
        before, after = self.tree(release), self.tree(rev)
        return {p.decode() for p in before.keys() | after.keys() if before.get(p) != after.get(p)}

    def ledger_paths(self, rev: str) -> set[str]:
        text = self.git(self.fork, "show", f"{rev}:gap/patches.md")
        return {line[len("- path: "):] for line in text.splitlines() if line.startswith("- path: ")}

    def message(self, rev: str) -> bytes:
        return self.raw(self.fork, "cat-file", "commit", rev).split(b"\n\n", 1)[1]

    def first_parents(self, rev: str, count: int) -> list[str]:
        return self.git(self.fork, "log", "--first-parent", f"-{count}", "--format=%s", rev).splitlines()


@pytest.fixture(scope="module")
def forked(tmp_path_factory) -> World:
    """Release 1 and the fork made from it."""
    world = World(tmp_path_factory.mktemp("forked") / "w")
    world.create_fork(world.r1)
    for repo in (world.up, world.bare, world.fork):  # every test copies them: one pack instead of a folder per object
        world.git(repo, "repack", "-a", "-d", "-q")
    return world


@pytest.fixture(scope="module")
def patched(tmp_path_factory, forked) -> World:
    """Three gap patches and release 2, which conflicts with none of them and names a new job service."""
    world = forked.copy(tmp_path_factory.mktemp("patched") / "w")
    world.patch(41, {"README.md": with_line(world.read("README.md"), 2, "gap 41")}, "GL#41\n\nGap-Patch: GL#41\n")
    world.patch(42, {"src/app.py": with_line(world.read("src/app.py"), 9, "gap 42")}, "GL#42\n\nGap-Patch: GL#42\n")
    world.patch(43, {"lib/data.txt": with_line(world.read("lib/data.txt"), 4, "gap 43")}, "GL#43\n\nGap-Patch: GL#43\n")
    world.r2 = world.release({"README.md": with_line(world.up_text("README.md"), 2, "upstream 2"),
                              "src/app.py": world.up_text("src/app.py") + "app 21\n",
                              ".gitlab-ci.yml": _job("sim", QDRANT_A)}, "Release 2")
    return world


@pytest.fixture(scope="module")
def straight(tmp_path_factory, patched) -> World:
    """The uninterrupted import of that release. Tests read it, or copy it."""
    world = patched.copy(tmp_path_factory.mktemp("straight") / "w")
    result = world.run(world.r2)
    world.tip, world.output = assert_ready(world, result, world.r2), result.stdout
    return world


@pytest.fixture(scope="module")
def unfinished(tmp_path_factory, patched) -> World:
    """That import killed right after its second re-applied patch."""
    world = patched.copy(tmp_path_factory.mktemp("unfinished") / "w")
    _interrupt(world, "cherry-pick", 2, '"$real" "$@"; kill -KILL 0')
    return world


@pytest.fixture
def world(tmp_path, forked) -> World:
    return forked.copy(tmp_path / "w")


def last(result) -> str:
    return result.stdout.rstrip("\n").splitlines()[-1]


def assert_one_stop(result, expected: str) -> None:
    assert result.returncode != 0, result.stdout[-3000:]
    assert last(result) == expected, result.stdout[-3000:]
    assert result.stdout.count("STOP:") == 1, result.stdout[-3000:]


def assert_ready(world: World, result, sha: str) -> str:
    assert result.returncode == 0, result.stdout[-4000:]
    assert last(result) == f"IMPORT READY {sha}"
    assert "STOP:" not in result.stdout
    tip = world.git(world.fork, "rev-parse", f"refs/heads/import/{sha}").strip()
    # Step 7, computed independently: outside the site layer the fork equals
    # the release except exactly the paths the ledger lists.
    assert world.drift(sha, tip) == world.ledger_paths(tip)
    # The gap release proof accepts the READY tip against the same release.
    assert release.verify_ledger_proof(world.fork, sha, tip) == sorted(world.ledger_paths(tip))
    return tip


def reapplied(world: World, sha: str) -> list[str]:
    return (world.releases / sha / "reapplied.txt").read_text().splitlines()


# -- imports -----------------------------------------------------------------

def test_a_complete_bundle_imports_cleanly_without_gap_patches(world):
    """The one import whose bundle the real bootstrap.sh checks and unpacks."""
    main = world.git(world.fork, "rev-parse", "origin/main").strip()
    bare = world.refs(world.bare)
    copy_task_tools(world.up)
    r2 = world.release({"README.md": with_line(world.up_text("README.md"), 1, "readme one"),
                        "docs/new.md": "new\n",
                        "airgap.env.example": "INTERNAL_REGISTRY=example\nNEW_SITE_KEY=\n",
                        "docs/release-notes.md": "# Release notes\n\n- added NEW_SITE_KEY\n"}, "Release 2", complete=True)

    # Nothing of the shell it is started from counts: a hook's repository, a site's airgap.env, a preview switch.
    result = world.run(r2, extra={"GIT_DIR": str(world.up / ".git"), "AIRGAP_ENV": "absent.env", "AIRGAP_DRYRUN": "?"})

    tip = assert_ready(world, result, r2)
    assert world.drift(r2, tip) == set()
    assert world.git(world.fork, "symbolic-ref", "HEAD").strip() == f"refs/heads/import/{r2}"
    assert world.message(tip) == f"Import upstream release {r2}\n\nUpstream-Release: {r2}\n".encode()
    assert world.git(world.fork, "rev-parse", f"{tip}^1", f"{tip}^2").split() == [main, r2]
    assert reapplied(world, r2) == []
    out = world.releases / r2
    assert (out / "bundle/release/dist/MANIFEST.txt").is_file()  # what the release's bootstrap writes last
    assert "+NEW_SITE_KEY=" in (out / "env-keys.diff").read_text()
    assert "+- added NEW_SITE_KEY" in (out / "release-notes.diff").read_text()
    assert "Job services" not in result.stdout
    assert world.refs(world.bare) == bare  # The script never pushes.


SERVICES_LINE = ("Job services: .gitlab-ci.yml names a job service image the last import's did not; "
                 'do the "Job services" follow-up (ADR-0009 §4, step 1) before the push')
NEXT_LINE = "Next: finish the follow-ups in ADR-0009 §4, then push with:"
QDRANT_A = "${CI_APPROVED_REGISTRY}/qdrant/qdrant@sha256:" + "a" * 64
QDRANT_B = "${CI_APPROVED_REGISTRY}/qdrant/qdrant@sha256:" + "b" * 64
PROBE_STORE = "${CI_APPROVED_REGISTRY}/openobserve/openobserve@sha256:" + "c" * 64
OWN_CI = (REPO / ".gitlab-ci.yml").read_text(encoding="utf-8")


def _job(name: str, *references: str, indent: str = "    ", inline: bool = False) -> str:
    """One job of a .gitlab-ci.yml with its services block."""
    if inline:
        services = f"  services: [{', '.join(references)}]\n"
    else:
        services = "  services:\n" + "".join(
            f"{indent}- name: {reference}\n{indent}  alias: {reference.split('/')[-1].split('@')[0]}\n"
            for reference in references)
    return f"{name}:\n{services}  script:\n    - run {name}\n"


# (what the release does to .gitlab-ci.yml, the file, whether the follow-up line is due)
JOB_SERVICE_RELEASES = [
    ("the file arrives with one job service", _job("sim", QDRANT_A), True),
    ("a comment, a script line and a second job on the same reference",
     "# header\n" + _job("sim", QDRANT_A).replace("    - name", "    # the mirrored service\n    - name")
     + "    - more\n" + _job("load", QDRANT_A), False),
    ("the pin of that service changes", _job("sim", QDRANT_B) + _job("load", QDRANT_B), True),
    ("a second service in a list at the key's own indentation",
     _job("sim", QDRANT_B) + _job("probes", QDRANT_B, PROBE_STORE, indent="  "), True),
    ("a job and its service reference leave", _job("sim", QDRANT_B), False),
    ("an inline list names another reference", _job("sim", QDRANT_A, inline=True), True),
    ("the file leaves", None, False),
    # This repository's own file, so the rule reads the form its services are written in.
    ("this repository's file arrives", OWN_CI, True),
    ("its text changes outside every services block", OWN_CI + "# a note\n", False),
    ("the pin of its last job service moves", "@sha256:".join([*OWN_CI.split("@sha256:")[:-1],
                                                               "d" * 64 + OWN_CI.split("@sha256:")[-1][64:]]), True),
]


def _merge_import(world: World, sha: str) -> None:
    """The maintainer merges the import's MR with a merge commit."""
    world.git(world.fork, "push", "-q", "origin", f"import/{sha}")
    world.git(world.fork, "switch", "-q", "-C", "main", "origin/main")
    world.git(world.fork, "merge", "-q", "--no-ff", "-m", f"Merge branch 'import/{sha}' into 'main'", f"import/{sha}")
    world.git(world.fork, "push", "-q", "origin", "main", f":import/{sha}")


def test_a_job_service_the_last_import_did_not_name_is_a_follow_up(world):
    """ADR-0009 §4 step 1, "Job services": due exactly when a services line of the release's .gitlab-ci.yml,
    or the default of its image variable, is not in the last import's. Asked of the script's own function,
    release by release; the line it leads to is read below."""
    functions, _ = (REPO / SCRIPT).read_text(encoding="utf-8").split('\nmain "$@"; exit "$?"\n')
    (world.root / "functions.sh").write_text(functions, encoding="utf-8")
    last_import = world.r1
    for what, ci, due in JOB_SERVICE_RELEASES:
        sha = world.commit(world.up, {".gitlab-ci.yml": ci, "README.md": what}, what)
        asked = subprocess.run(["sh", "-c", ". ./functions.sh; cd upstream; job_services_changed"], cwd=world.root,
                               env={**world.env(), "LC_ALL": "C", "SHA": sha, "PREV": last_import}, check=False)
        assert asked.returncode == (0 if due else 1), what
        last_import = sha


def test_ledgered_patches_reapply_in_ledger_order_and_again_on_the_next_release(world):
    app = world.read("src/app.py")
    p11 = world.patch(11, {"src/app.py": with_line(app, 3, "gap 11")}, "GL#11 change\n\nGap-Patch: GL#11\n",
                      "Title: first\n")
    p12 = world.patch(12, {"lib/data.txt": with_line(world.read("lib/data.txt"), 2, "gap 12")},
                      "GL#12 change\n\nGap-Patch: GL#12\n")
    # GL#13 builds on GL#11: re-applied in any other order, it conflicts.
    p13 = world.patch(13, {"src/app.py": with_line(world.read("src/app.py"), 3, "gap 13")},
                      "GL#13 change\n\nGap-Patch: GL#13\n", "Title: third\n")
    r2 = world.release({"src/app.py": with_line(world.up_text("src/app.py"), 18, "upstream 18"),
                        "README.md": world.up_text("README.md") + "more\n"}, "Release 2")

    result = world.run(r2)

    tip = assert_ready(world, result, r2)
    rows = [row.split() for row in reapplied(world, r2)]
    assert [row[:3] for row in rows] == [["reapplied", "GL#11", p11], ["reapplied", "GL#12", p12],
                                         ["reapplied", "GL#13", p13]]
    new = [row[3] for row in rows]
    assert world.first_parents(tip, 9) == [
        f"Re-apply gap patches after importing {r2}", "GL#13 change", "GL#12 change", "GL#11 change",
        f"Import upstream release {r2}", f"Set aside gap patches before importing {r2}",
        'Revert "GL#11 change"', 'Revert "GL#12 change"', 'Revert "GL#13 change"']
    for old, made in zip((p11, p12, p13), new, strict=True):
        assert world.message(made) == world.message(old)
    assert world.git(world.fork, "rev-list", "--reverse", f"{tip}~4..{tip}~1").split() == new
    assert world.read("gap/patches.md") == (
        TITLE + f"## GL#11 {new[0]}\n- path: src/app.py\nTitle: first\n"
        f"## GL#12 {new[1]}\n- path: lib/data.txt\n"
        f"## GL#13 {new[2]}\n- path: src/app.py\nTitle: third\n")
    app = world.read("src/app.py").splitlines()
    assert (app[2], app[17]) == ("gap 13", "upstream 18")

    # The next ordinary operation: the maintainer merges the MR, and the next
    # release imports on top of it, re-applying the re-applied copies.
    _merge_import(world, r2)
    r3 = world.release({"lib/data.txt": with_line(world.up_text("lib/data.txt"), 5, "upstream 5")}, "Release 3")

    result = world.run(r3)

    tip3 = assert_ready(world, result, r3)
    assert [row.split()[:3] for row in reapplied(world, r3)] == [
        ["reapplied", "GL#11", new[0]], ["reapplied", "GL#12", new[1]], ["reapplied", "GL#13", new[2]]]
    assert world.git(world.fork, "rev-parse", f"{tip3}~4^2").strip() == r3
    assert world.read("lib/data.txt").splitlines()[1:] == ["gap 12", "data 3", "data 4", "upstream 5"]


def test_a_conflicting_or_empty_patch_stays_set_aside_and_an_absorbed_path_leaves_the_ledger(world):
    """The release conflicts with GL#21, makes GL#22's change itself and one of the two that GL#23 makes.
    The re-applied copy changes only the other path, so its ledger section lists only that one."""
    noted, app = "# Release notes\n\ngap 23\n", with_line(world.up_text("src/app.py"), 5, "same fix")
    p21 = world.patch(21, {"README.md": with_line(world.read("README.md"), 2, "gap 2")},
                      "GL#21 conflicts\n\nGap-Patch: GL#21\n")
    p22 = world.patch(22, {"lib/data.txt": with_line(world.read("lib/data.txt"), 1, "same fix")},
                      "GL#22 upstream makes it too\n\nGap-Patch: GL#22\n")
    p23 = world.patch(23, {"docs/release-notes.md": noted, "src/app.py": app},
                      "GL#23 survives\n\nGap-Patch: GL#23\n", "Title: survives\n")
    r2 = world.release({"README.md": with_line(world.up_text("README.md"), 2, "upstream 2"),
                        "lib/data.txt": with_line(world.up_text("lib/data.txt"), 1, "same fix"), "src/app.py": app}, "Release 2")

    result = world.run(r2)

    tip = assert_ready(world, result, r2)
    rows = reapplied(world, r2)
    assert rows[:2] == [f"set-aside GL#21 {p21}", f"set-aside GL#22 {p22}"]
    assert rows[2].split()[:3] == ["reapplied", "GL#23", p23]
    notes = (f"GL#21 {p21}: not re-applied on upstream release {r2}; rework or retire\n"
             f"GL#22 {p22}: not re-applied on upstream release {r2}; rework or retire\n"
             f"GL#23 {p23}: upstream release {r2} made its change to src/app.py; the ledger no longer lists that path\n")
    assert (world.releases / r2 / "issue-notes.txt").read_text() == notes
    for note in notes.splitlines():
        assert f"  {note}\n" in result.stdout
    assert world.read("gap/patches.md") == (
        TITLE + f"## GL#23 {rows[2].split()[3]}\n- path: docs/release-notes.md\nTitle: survives\n")
    assert world.read("README.md") == world.up_text("README.md")
    assert world.drift(r2, tip) == {"docs/release-notes.md"}
    _merge_import(world, r2)
    assert release.verify_ledger_proof(world.fork, r2, "origin/main") == ["docs/release-notes.md"]


# -- stops ---------------------------------------------------------------------

def test_unexpected_merge_conflict_stops_and_a_rerun_resets_to_the_same_stop(world):
    world.stray({"README.md": with_line(world.read("README.md"), 4, "gap 4")})
    r2 = world.release({"README.md": with_line(world.up_text("README.md"), 4, "upstream 4")}, "Release 2")
    expected = (f"STOP: conflict in: README.md; an unledgered change on main overlaps the release: rerun resets, "
                f'then open GitLab issue "Release import {r2} stopped" with the last 20 lines of this output')

    first = world.run(r2)
    assert_one_stop(first, expected)
    assert (world.fork / ".git" / "MERGE_HEAD").is_file()

    again = world.run(r2)
    assert_one_stop(again, expected)
    assert "Aborting the unfinished import's merge, revert or cherry-pick" in again.stdout


def test_an_unledgered_change_on_top_of_a_patch_stops_the_set_aside_and_only_a_made_stash_is_named(world):
    """The rerun stashes the conflict and stops there again. Resolved to HEAD, a conflict leaves a non-empty
    status and nothing to stash: no line is printed then, least of all one that names the older stash."""
    p71 = world.patch(71, {"README.md": with_line(world.read("README.md"), 6, "gap 71")},
                      "GL#71\n\nGap-Patch: GL#71\n")
    world.stray({"README.md": with_line(world.read("README.md"), 6, "unledgered on top")})
    r2 = world.release({"src/app.py": world.up_text("src/app.py") + "more\n"}, "Release 2")
    expected = (f"STOP: cannot set aside gap patch {p71}; an unledgered change overlaps it: rerun resets, "
                f'then open GitLab issue "Release import {r2} stopped" with the last 20 lines of this output')

    assert_one_stop(world.run(r2), expected)
    stashing = world.run(r2)
    assert_one_stop(stashing, expected)
    assert len(STASHED.findall(stashing.stdout)) == 1, stashing.stdout[-3000:]
    older = world.git(world.fork, "rev-parse", "refs/stash").strip()
    world.git(world.fork, "checkout", "--ours", "--", "README.md")  # Resolved to HEAD, not staged.
    assert world.git(world.fork, "status", "--porcelain") != ""

    again = world.run(r2)

    assert_one_stop(again, expected)
    assert "Stashed" not in again.stdout and older not in again.stdout, again.stdout[-3000:]
    assert world.git(world.fork, "stash", "list", "--format=%H") == f"{older}\n"


def test_a_stray_change_outside_the_site_layer_is_caught_by_step_7(world):
    world.patch(31, {"src/app.py": with_line(world.read("src/app.py"), 7, "gap 31")}, "GL#31\n\nGap-Patch: GL#31\n")
    world.stray({"src/stray.py": "unledgered\n", ".gitlab-ci.yml": "unledgered\n"})
    r2 = world.release({"README.md": world.up_text("README.md") + "more\n"}, "Release 2")

    result = world.run(r2)

    assert_one_stop(result, "STOP: upstream-owned paths differ from the ledger (above: < ledgered only, "
                             "> changed only); ledger the change or revert it on main through an MR, then rerun")
    assert "> src/stray.py\n" in result.stdout and "> .gitlab-ci.yml\n" in result.stdout
    assert "\n< " not in result.stdout


NOT_SIGNED = ("STOP: the bundle is not signed by SNEAKERNET_TRUSTED_PUB (FAIL line above); do not import it: "
              "ask for a correctly signed bundle")
NOT_UPSTREAM = ("STOP: the bundle is not an upstream release (its MANIFEST origin is not upstream; FAIL line "
                "above); do not import it: only signed upstream releases are imported")
NOT_LISTED = ("STOP: a bundle member does not match the signed SHA256SUMS; do not import it: copy the "
              "tarball again or ask for a new bundle")
NO_ANCHOR = ("STOP: no trust anchor: SNEAKERNET_TRUSTED_PUB must name the release public key received out of "
             "band (there is no trust on first use); ask the gap maintainer for it, then rerun")
IMPORTED = ("STOP: {sha} is already imported (origin/main contains it: it is the last import or older); "
            "there is nothing to import")
LEDGER = "; fix the ledger on main through an MR, then rerun"
NOT_A_HEADING = 'gap/patches.md line {line} is not a ledger heading "## GL#NNN <full commit sha>"'
PATH_FIRST = "gap/patches.md line {line} lists a path before the first ledger heading"
REFUSALS = {
    "bad-signature": NOT_SIGNED,
    "other-key": NOT_SIGNED,
    "corrupt-member": NOT_LISTED,
    "list-member-twice": NOT_LISTED,
    "manifest-sha-two-spaces": "STOP: MANIFEST sha is not {sha}; check SHA against the tarball name and rerun",
    "manifest-value-carriage-return": NOT_UPSTREAM,
    "bootstrap-refuses": "STOP: the release bootstrap refused the bundle (FAIL line above); do not import it: ask for "
                         "a new bundle",
    "no-anchor": NO_ANCHOR,
    "missing-anchor-file": NO_ANCHOR,
    "head-differs": "STOP: repo.bundle HEAD is not the MANIFEST sha {sha}; do not import it: ask for a new bundle",
    "equal": IMPORTED,
    "older": IMPORTED,
    "not-descendant": "STOP: {sha} does not descend from the last import {prev}; import the releases in order, "
                      "or ask the gap maintainer",
    **dict.fromkeys(("tracks-gap", "tracks-gitlab"),
                    "STOP: the release tracks gap/ or .gitlab/; do not import it: report it upstream"),
    "ledger-duplicate": "STOP: gap/patches.md lists gap patch {dup} twice" + LEDGER,
    "ledger-merge": "STOP: gap/patches.md names {dup}, which is a merge commit, not a gap patch commit" + LEDGER,
    "ledger-unknown": "STOP: gap/patches.md names {dup}, which is not a commit on origin/main" + LEDGER,
    "ledger-heading": f"STOP: {NOT_A_HEADING.format(line=4)}{LEDGER}",
    "ledger-path-first": f"STOP: {PATH_FIRST.format(line=3)}{LEDGER}",
    "in-progress": "STOP: a merge, revert, cherry-pick or rebase is in progress in FORK outside an unfinished import; "
                   "finish or abort it (git status shows which), then rerun",
    "backslash": "STOP: R must not contain a backslash (the release bootstrap cannot handle one); use another path "
                 "and rerun",
    **dict.fromkeys(("r-inside-fork", "r-through-a-link"), "STOP: R must be outside FORK; choose R outside the clone and rerun"),
    "r-relative": "STOP: R must be an absolute path; fix it and rerun",
    "r-not-sha": "STOP: R must end in /{sha} (R=/abs/path/releases/{sha}), because the reset deletes R; "
                 "fix R and rerun",
    **dict.fromkeys(("r-holds-fork", "r-holds-anchor", "r-holds-bundle"),
                    "STOP: FORK, BUNDLE and SNEAKERNET_TRUSTED_PUB must be outside R, because the reset deletes R; "
                    "move them or choose another R, then rerun"),
    "fork-below-its-top": "STOP: FORK is not the top of a git clone; set FORK to the GitLab fork clone and rerun",
    **dict.fromkeys(("sha-short", "sha-capitals"), "STOP: SHA must be the 40-hex release sha from the tarball name "
                                                   "qdrant-pdf-rag-<SHA>.tar; fix SHA and rerun"),
    "other-bundle": "STOP: BUNDLE must be the file qdrant-pdf-rag-{sha}.tar; fix BUNDLE or SHA and rerun",
    **dict.fromkeys(("checksum-of-another-file", "tarball-damaged"),
                    "STOP: the tarball does not match {bundle}.sha256; copy the tarball again and rerun"),
}
TAMPERED = ("bad-signature", "corrupt-member", "list-member-twice", "manifest-sha-two-spaces",
            "manifest-value-carriage-return", "bootstrap-refuses")


def _tamper(case: str):
    """The members as the case changes them. All but the first two are signed again: the signature and every
    checksum hold, and only what reads the member refuses the bundle."""
    def change(stage: Path) -> None:
        manifest, listed = stage / "MANIFEST.txt", stage / "SHA256SUMS"
        if case == "bad-signature":
            listed.write_text(listed.read_text() + "0" * 64 + "  injected\n")
            return
        if case == "corrupt-member":
            (stage / "sbom.json").write_bytes(b"{}\n")
            return
        if case == "manifest-sha-two-spaces":
            manifest.write_text(manifest.read_text().replace("sha: ", "sha:  ", 1))
        elif case == "manifest-value-carriage-return":
            manifest.write_bytes(manifest.read_bytes() + b"note: a\rjunk\n")
        elif case == "bootstrap-refuses":
            (stage / "bootstrap.sh").write_text("exit 1\n")
        names = [entry.split()[1] for entry in listed.read_text().splitlines()]
        if case == "list-member-twice":
            names.append(names[0])
        listed.write_text("".join(f"{sha256_bytes((stage / name).read_bytes())}  {name}\n" for name in names))
        sign_sums(stage, release_key())
    return change


@pytest.mark.parametrize("case", sorted(REFUSALS))
def test_refusals_change_nothing(patched, tmp_path, case):
    world = patched.copy(tmp_path / "w")
    extra: dict[str, str | None] = {}
    sha, prev, dup, ledger = world.r2, world.r1, "", world.read("gap/patches.md")
    bundle, other = (world.bundles / f"qdrant-pdf-rag-{name}.tar" for name in (sha, prev))
    if case in TAMPERED:
        world.bundle(sha, tamper=_tamper(case))
    elif case == "other-key":
        world.bundle(sha, signer="gap")
    elif case in ("sha-short", "sha-capitals"):  # File name, MANIFEST and R agree with it.
        sha = sha[:39] if case == "sha-short" else sha.upper()
        world.bundle(sha)
    elif case == "checksum-of-another-file":
        shutil.copy(f"{other}.sha256", f"{bundle}.sha256")
    elif case == "tarball-damaged":  # tar still reads it.
        bundle.write_bytes(bundle.read_bytes() + bytes(512))
    elif case in ("no-anchor", "missing-anchor-file"):
        extra["SNEAKERNET_TRUSTED_PUB"] = None if case == "no-anchor" else str(world.root / "trust" / "absent.pub")
    elif case == "head-differs":
        sha = world.commit(world.up, {"README.md": "three\n"}, "Release 3")
        world.git(world.up, "reset", "-q", "--hard", "HEAD~1")  # repo.bundle HEAD: Release 2.
        world.bundle(sha)
    elif case == "equal":
        sha = world.r1
    elif case == "older":
        world = World(tmp_path / "older")
        world.create_fork(world.release({"README.md": "two\n"}, "Release 2"))
        sha = world.r1
    elif case == "not-descendant":
        world.git(world.up, "switch", "-q", "--orphan", "side")
        copy_repo_files(world.up, *SHIPPED)
        sha = world.release({"README.md": "side\n"}, "Unrelated release")
    elif case in ("tracks-gap", "tracks-gitlab"):
        sha = world.release({f"{case.replace('tracks-', '').replace('gitlab', '.gitlab')}/README.md": "no\n"}, "Release 3")
    elif case == "ledger-heading":
        world.stray({"gap/patches.md": TITLE + "## Notes\n"})
    elif case == "ledger-path-first":
        world.stray({"gap/patches.md": with_line(ledger, 3, "- path: README.md")})
    elif case in ("ledger-duplicate", "ledger-unknown"):
        dup = ledger.splitlines()[3].split()[2] if case == "ledger-duplicate" else "1" * 40
        world.stray({"gap/patches.md": ledger + f"## GL#62 {dup}\n"})
    elif case == "ledger-merge":
        world.git(world.fork, "switch", "-q", "-c", "feat")
        world.commit(world.fork, {"src/app.py": "gap\n"}, "GL#63\n\nGap-Patch: GL#63\n")
        world.git(world.fork, "switch", "-q", "main")
        world.git(world.fork, "merge", "-q", "--no-ff", "-m", "Merge GL#63", "feat")
        dup = world.git(world.fork, "rev-parse", "HEAD").strip()
        world.stray({"gap/patches.md": ledger + f"## GL#63 {dup}\n- path: src/app.py\n"})
        with pytest.raises(release.ReleaseStop) as refused:
            release.verify_ledger_proof(world.fork, world.r1, "origin/main")
        assert str(refused.value) == f"STOP: gap/patches.md names {dup}, which is a merge commit, not a gap patch commit"
    elif case == "in-progress":
        world.git(world.fork, "switch", "-q", "-c", "topic")
        world.commit(world.fork, {"README.md": "topic\n"}, "Topic")
        world.git(world.fork, "switch", "-q", "main")
        world.commit(world.fork, {"README.md": "main\n"}, "Main")
        subprocess.run(["git", "merge", "topic"], cwd=world.fork, env=world.env(), capture_output=True, check=False)
        assert (world.fork / ".git" / "MERGE_HEAD").is_file()
    elif case == "r-holds-fork":
        world.git(world.root, "clone", "-q", str(world.bare), str(world.releases / sha / "fork"))
        extra["FORK"] = str(world.releases / sha / "fork")
    elif case in ("r-holds-anchor", "r-holds-bundle"):
        name, kept = ("SNEAKERNET_TRUSTED_PUB", world.anchor) if case == "r-holds-anchor" else ("BUNDLE", bundle)
        extra[name] = str(world.releases / sha / kept.name)
        (world.releases / sha).mkdir(parents=True)
        shutil.copy(kept, extra[name] or "")
    else:
        (world.root / "link").symlink_to(world.fork)
        name, value = {
            "backslash": ("R", world.root / "back\\slash" / sha), "r-inside-fork": ("R", world.fork / "releases" / sha),
            "r-not-sha": ("R", world.releases / "current"), "r-through-a-link": ("R", world.root / "link" / sha),
            "r-relative": ("R", Path(world.releases.name, sha)), "fork-below-its-top": ("FORK", world.fork / "src"),
            "other-bundle": ("BUNDLE", other)}[case]
        extra[name] = str(value)
    fork_refs, bare_refs = world.refs(world.fork), world.refs(world.bare)
    status = world.git(world.fork, "status", "--porcelain")

    result = world.run(sha, extra=extra)

    assert_one_stop(result, REFUSALS[case].format(sha=sha, prev=prev, dup=dup, bundle=bundle))
    assert world.refs(world.fork) == fork_refs
    assert world.git(world.fork, "status", "--porcelain") == status
    assert world.refs(world.bare) == bare_refs


NO_PYTHON = ("STOP: python3 is required by the release reader and this host has none on PATH; nothing was "
             "changed: install python3, then rerun")


def test_a_host_without_python3_is_told_so_before_anything_changes(patched, tmp_path):
    """Step 1 asks the release reader, which needs python3. Without one a valid release stops at
    the input check with that cause and no line about the bundle."""
    world = patched.copy(tmp_path / "w")
    tools = tmp_path / "tools"
    tools.mkdir()
    names = {tool.name: tool for directory in reversed(PATH.split(os.pathsep)) for tool in Path(directory).iterdir()}
    for name, tool in names.items():
        if not name.startswith("python"):
            (tools / name).symlink_to(tool)
    assert shutil.which("python3", path=str(tools)) is None
    assert all(shutil.which(tool, path=str(tools)) for tool in TOOLS)
    before = _snapshot(world, world.r2)

    result = world.run(world.r2, extra={"PATH": str(tools)})

    assert_one_stop(result, NO_PYTHON)
    assert "FAIL" not in result.stdout and "not found" not in result.stdout
    assert _snapshot(world, world.r2) == before
    assert not (world.releases / world.r2).exists()


# -- members the signature does not cover ---------------------------------------

def _member(name: str, kind: bytes = tarfile.REGTYPE, link: str = "", data: bytes = b"planted\n"):
    info = tarfile.TarInfo(name)
    info.type, info.linkname = kind, link
    if kind == tarfile.REGTYPE:
        info.size = len(data)
        return info, io.BytesIO(data)
    return info, None


NOT_REGULAR = ("STOP: the tarball holds a member that is not a regular file (a link, directory or device); "
               "do not import it: ask for a new bundle")
NOT_PLAIN = ("STOP: the tarball holds a member that is not a plain file name (a path, .. or an unusual character) "
             "or holds one name twice; do not import it: ask for a new bundle")
UNLISTED = ("STOP: the tarball holds a member that the signed SHA256SUMS does not list; do not import it: "
            "ask for a new bundle")
HOSTILE = {
    # A wrongly signed bundle aims a scratch name at a file outside R.
    "symlink-wrong-key": ("gap", lambda w: [_member("empty.env", tarfile.SYMTYPE, str(w.root / "victim.txt"))],
                          NOT_REGULAR),
    # A correctly signed bundle aims another scratch name at it.
    "symlink-signed": ("upstream", lambda w: [_member("patches.before", tarfile.SYMTYPE, str(w.root / "victim.txt"))],
                       NOT_REGULAR),
    "hardlink": ("upstream", lambda w: [_member("reapplied.txt", tarfile.LNKTYPE, str(w.root / "victim.txt"))],
                 NOT_REGULAR),
    "directory": ("upstream", lambda w: [_member("release", tarfile.DIRTYPE)], NOT_REGULAR),
    "dotdot": ("upstream", lambda w: [_member("../../escaped.txt")], NOT_PLAIN),
    "absolute": ("upstream", lambda w: [_member(str(w.root / "escaped.txt"))], NOT_PLAIN),
    "repeated-name": ("upstream", lambda w: [_member("sbom.json", data=b"{}\n")], NOT_PLAIN),
    "unlisted": ("upstream", lambda w: [_member("notes.txt")], UNLISTED),
}


def _outside(world: World, sha: str) -> dict[str, tuple[bytes, int]]:
    """Every file under the world root except the run's own: R, the fork's
    git directory (step 0 fetches) and TMPDIR."""
    skip = (world.releases / sha, world.fork / ".git", world.root / "tmp")
    return {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(world.root.rglob("*"))
            if p.is_file() and not p.is_symlink() and not any(p.is_relative_to(s) for s in skip)}


@pytest.mark.parametrize("case", sorted(HOSTILE))
def test_members_the_signature_does_not_cover_are_refused_before_use(patched, tmp_path, case):
    world = patched.copy(tmp_path / "w")
    (world.root / "victim.txt").write_text("keep\n")
    signer, members, expected = HOSTILE[case]
    world.bundle(world.r2, signer=signer, append=members)
    before, fork_refs = _outside(world, world.r2), world.refs(world.fork)

    result = world.run(world.r2)

    assert_one_stop(result, expected)
    assert _outside(world, world.r2) == before  # The victim as it was, and no file beside R.
    assert world.refs(world.fork) == fork_refs


# -- reruns ----------------------------------------------------------------------

def _snapshot(world: World, sha: str) -> dict[str, object]:
    out = world.releases / sha
    files = {str(p.relative_to(out)): (p.read_bytes(), p.stat().st_mtime_ns)
             for p in sorted(out.rglob("*")) if p.is_file() and not p.is_symlink()}
    return {"fork": world.refs(world.fork), "bare": world.refs(world.bare),
            "head": world.git(world.fork, "rev-parse", "--symbolic-full-name", "HEAD"),
            "status": world.git(world.fork, "status", "--porcelain", "--ignored"), "files": files}


def test_a_rerun_after_success_changes_nothing_and_ends_with_the_same_lines(straight, tmp_path):
    r2, summary = straight.r2, straight.output[straight.output.index("Gap patches ("):]
    assert summary.splitlines()[-4:] == [SERVICES_LINE, NEXT_LINE, f"  git -C '{straight.fork}' push origin 'import/{r2}'",
                                         f"IMPORT READY {r2}"]
    assert "sha256:" not in summary  # The line about job services names no image.
    world = straight.copy(tmp_path / "w")
    before = _snapshot(world, r2)

    again = world.run(r2)

    assert_ready(world, again, r2)
    assert again.stdout == (f"import/{r2} is already imported and unchanged since IMPORT READY; nothing changed\n"
                            + summary.replace(str(straight.root), str(world.root)))
    assert _snapshot(world, r2) == before

    # origin/main moved after IMPORT READY: the untouched branch is rebuilt on it.
    other = world.root / "maintainer"
    world.git(world.root, "clone", "-q", str(world.bare), str(other))
    moved = world.commit(other, {"gap/records/2026-10-30-note.md": "note\n"}, "Record")
    world.git(other, "push", "-q", "origin", "main")
    tip = assert_ready(world, world.run(r2), r2)
    assert world.git(world.fork, "merge-base", tip, moved).strip() == moved

    # A follow-up commit after IMPORT READY (§4: keys in gap/config/) is never
    # reset away: a rerun stops and keeps it.
    keys = world.commit(world.fork, {"gap/config/airgap.env": "NEW_SITE_KEY=x\n"}, "Apply key changes")
    assert_one_stop(world.run(r2), (
        f"STOP: import/{r2} changed after IMPORT READY; push it as it is with: "
        f"git -C '{world.fork}' push origin 'import/{r2}', and fix forward on its MR, or ask the gap maintainer"))
    assert world.git(world.fork, "rev-parse", f"import/{r2}").strip() == keys


def _interrupt(world: World, sub: str, at: int, end: str):
    """Run the import of release 2 with git wrapped: its at-th call of sub does `end`."""
    wrap = world.root / "wrap"
    wrap.mkdir()
    (wrap / "git").write_text(f"""#!/bin/sh
real={shutil.which("git")}
sub=$1
[ "$sub" != -C ] || sub=$3
if [ "$sub" = {sub} ]; then
    echo >> '{wrap}/calls'
    if [ "$(grep -c '' '{wrap}/calls')" = {at} ]; then {end}; fi
fi
exec "$real" "$@"
""")
    (wrap / "git").chmod(0o755)
    result = world.run(world.r2, path_prefix=str(wrap))
    assert result.returncode != 0 and "IMPORT READY" not in result.stdout
    return result


STASHED = re.compile(r'^Stashed the unfinished import\'s uncommitted changes as "import_release ([0-9a-f]{40}) '
                     r'(\d{8}T\d{6}Z)"; restore them with: git -C (.+) stash apply ([0-9a-f]{40})$', re.MULTILINE)


def test_a_failing_command_stops_with_its_step_and_the_rerun_converges(patched, straight, tmp_path):
    """The re-applied ledger is not committed. A run killed after any of its writes is
    tests/test_specs_gap_import_conformance.py."""
    world, r2 = patched.copy(tmp_path / "w"), patched.r2
    assert_one_stop(_interrupt(world, "commit", 3, "exit 1"),
                    f"STOP: step 6 (re-apply the gap patches) failed (exit 1); rerun the same command "
                    f"to reset and resume; if it stops here again, open GitLab issue "
                    f'"Release import {r2} stopped" with the last 20 lines of this output')

    resumed = world.run(r2)

    assert assert_ready(world, resumed, r2) == straight.tip
    # The script's own commits are rebuilt, never kept under a second name.
    assert world.refs(world.fork, stash=False) == straight.refs(straight.fork)
    assert reapplied(world, r2) == reapplied(straight, r2)
    assert world.git(world.fork, "status", "--porcelain") == ""
    # Uncommitted state left on the import branch is stashed, never discarded.
    stashed = STASHED.findall(resumed.stdout)
    assert len(stashed) == 1, resumed.stdout[-3000:]
    assert world.git(world.fork, "stash", "list", "--format=%gs") == f"On import/{r2}: import_release {r2} {stashed[0][1]}\n"


# -- step 0 never loses work -----------------------------------------------------

DIRTY = "STOP: {fork} has local changes (listed above); commit or remove them, or ask the gap maintainer, then rerun"
FAKE_DATE = """#!/bin/sh
for a in "$@"; do case "$a" in +%Y%m%dT%H%M%SZ) echo 20261031T000000Z; exit 0 ;; esac; done
exec date "$@"
"""


def _stops_in_place(world: World, expected: str, **how) -> None:
    """The run ends with this STOP and set nothing aside: no stash, no renamed or deleted branch, the same files."""
    def state():
        return (world.refs(world.fork), world.git(world.fork, "log", "-1", "--format=%H %D"),
                world.git(world.fork, "status", "--porcelain"), world.read("README.md"))
    before = state()
    stopped = world.run(world.r2, **how)
    assert_one_stop(stopped, expected)
    assert "Stashed" not in stopped.stdout
    assert state() == before


def _operator_commit(world: World) -> str:
    return world.commit(world.fork, {"src/app.py": world.read("src/app.py") + "operator fix\n"}, "Operator fix")


def _kept(world: World, result, added: str) -> str:
    """The stamp of the one branch that the run says it kept the added commit as."""
    stamps = re.findall(rf"^Kept the unfinished import's commits as branch import/{world.r2}-(\d{{8}}T\d{{6}}Z)$",
                        result.stdout, re.MULTILINE)
    assert len(stamps) == 1, result.stdout[-3000:]
    assert world.git(world.fork, "rev-parse", f"refs/heads/import/{world.r2}-{stamps[0]}").strip() == added
    return stamps[0]


def test_work_on_an_unfinished_import_is_kept_under_printed_names_and_the_import_converges(unfinished, straight, tmp_path):
    """Every stop comes before anything is set aside. Then a commit someone added is kept as a branch and
    an edit as a stash, and the import still ends as the uninterrupted run did."""
    world, r2, edit = unfinished.copy(tmp_path / "w"), unfinished.r2, "operator edit\n"
    added = _operator_commit(world)
    (world.fork / "README.md").write_text(edit)
    (world.fork / "notes.txt").write_text("untracked\n")
    _stops_in_place(world, DIRTY.format(fork=world.fork))
    (world.fork / "notes.txt").unlink()

    taken = f"import/{r2}-20261031T000000Z"  # A kept-branch name that exists; the next run has a new second.
    world.git(world.fork, "branch", taken, "origin/main")
    fake = world.root / "fakedate"
    fake.mkdir()
    (fake / "date").write_text(FAKE_DATE.replace("exec date", f"exec {shutil.which('date')}"))
    (fake / "date").chmod(0o755)
    _stops_in_place(world, f"STOP: cannot keep import/{r2} as {taken}, which exists; "
                           "rerun in a second, or ask the gap maintainer", path_prefix=str(fake))
    world.git(world.fork, "branch", "-q", "-D", taken)

    resumed = world.run(r2)

    assert assert_ready(world, resumed, r2) == straight.tip
    stamp = _kept(world, resumed, added)
    stashed = STASHED.findall(resumed.stdout)
    assert len(stashed) == 1, resumed.stdout[-3000:]
    name, stashed_at, fork, commit = stashed[0]
    assert (name, stashed_at, shlex.split(fork)) == (r2, stamp, [str(world.fork)])
    assert world.refs(world.fork, stash=False).replace(f"refs/heads/import/{r2}-{stamp} {added}\n", "") == (
        straight.refs(straight.fork))
    assert world.git(world.fork, "stash", "list", "--format=%H %gs") == f"{commit} On import/{r2}: import_release {r2} {stamp}\n"
    world.git(world.fork, "stash", "apply", "-q", commit)
    assert world.read("README.md") == edit


def test_an_edit_on_another_branch_always_stops_and_the_added_commit_is_kept(unfinished, straight, tmp_path):
    world = unfinished.copy(tmp_path / "w")
    added = _operator_commit(world)
    world.git(world.fork, "switch", "-q", "main")
    (world.fork / "README.md").write_text("operator edit\n")
    _stops_in_place(world, DIRTY.format(fork=world.fork))
    world.git(world.fork, "checkout", "--", "README.md")  # The operator's own call.

    resumed = world.run(world.r2)

    assert assert_ready(world, resumed, world.r2) == straight.tip
    kept = f"refs/heads/import/{world.r2}-{_kept(world, resumed, added)} {added}\n"
    assert world.refs(world.fork).replace(kept, "") == straight.refs(straight.fork)  # And no stash.


def test_a_rebase_or_am_in_progress_stops_before_anything_is_set_aside(unfinished, tmp_path):
    """The script never starts a rebase or git am, so one in
    progress on the unfinished import stops step 0 with nothing set aside."""
    world = unfinished.copy(tmp_path / "w")
    world.git(world.fork, "switch", "-q", "-c", "side", "origin/main")
    side = world.commit(world.fork, {"src/app.py": world.read("src/app.py") + "side tail\n"}, "Side")
    world.git(world.fork, "switch", "-q", "-")
    (world.root / "side.patch").write_text(world.git(world.fork, "format-patch", "-1", "--stdout", side))
    am = subprocess.run(["git", "am", "-3", str(world.root / "side.patch")], cwd=world.fork, env=world.env(),
                        capture_output=True, text=True, check=False)
    assert am.returncode != 0  # A conflict leaves the am in progress.

    _stops_in_place(world, "STOP: a rebase or git am is in progress in FORK; finish or abort it "
                           "(git status shows which), then rerun")
    assert (world.fork / ".git" / "rebase-apply").is_dir()


def test_a_detached_head_on_an_unreferenced_commit_stops_until_a_branch_keeps_it(patched, straight, tmp_path):
    """Step 0 switches away from HEAD. A detached
    HEAD on a commit no ref contains would then be reachable only from the
    HEAD reflog, so step 0 stops first, changing nothing. Once a branch keeps
    the commit, the rerun converges to the uninterrupted result."""
    world, r2 = patched.copy(tmp_path / "w"), patched.r2
    world.git(world.fork, "switch", "-q", "--detach", "origin/main")
    orphan = world.commit(world.fork, {"src/app.py": world.read("src/app.py") + "detached work\n"}, "Detached")

    _stops_in_place(world, f"STOP: HEAD in FORK is detached at commit {orphan}, which no branch, tag or remote branch "
                           f"contains; keep it with: git -C '{world.fork}' branch <name> HEAD, then rerun")

    world.git(world.fork, "branch", "keep", "HEAD")  # The fix the STOP names; HEAD stays detached.
    assert assert_ready(world, world.run(r2), r2) == straight.tip
    assert world.git(world.fork, "rev-parse", "refs/heads/keep").strip() == orphan


# The documented heading is "## GL#NNN <full commit sha>"; each of these only
# looks like one: a `#` comes before the line's first ASCII letter or digit.
# Values: the ledger line replaced, its new text ({sha}: that line's patch) and
# the reason both readers give.
NEAR_MISS = {
    "no-space": (4, "##GL#41 {sha}", NOT_A_HEADING),
    "leading-space": (4, " ## GL#41 {sha}", NOT_A_HEADING),
    "tab": (4, "##\tGL#41 {sha}", NOT_A_HEADING),
    "leading-tab": (4, "\t## GL#41 {sha}", NOT_A_HEADING),
    "three-hashes": (4, "### GL#41 {sha}", NOT_A_HEADING),
    "lowercase": (4, "## gl#41 {sha}", NOT_A_HEADING),
    "crlf": (4, "## GL#41 {sha}\r", NOT_A_HEADING),
    "file-separator": (4, "\x1c## GL#41 {sha}", NOT_A_HEADING),
    "no-break-space": (4, "\u00a0## GL#41 {sha}", NOT_A_HEADING),
    # One `#`: before the first exact heading, under a re-applied section and
    # under a set-aside one (the release conflicts with GL#41).
    "single-hash-before-first-heading": (4, "# GL#41 {sha}", NOT_A_HEADING),
    "single-hash-under-reapplied": (8, "# GL#43 {sha}", NOT_A_HEADING),
    "single-hash-under-set-aside": (6, "# GL#42 {sha}", NOT_A_HEADING),
    "path-before-first-heading": (3, "- path: README.md", PATH_FIRST),
}


@pytest.mark.parametrize("case", sorted(NEAR_MISS))
def test_the_import_and_the_gap_release_proof_refuse_a_near_miss_heading_alike(patched, tmp_path, case):
    """A near-miss heading would hide its gap patch from the set-aside. Both read the same rule: the import in
    awk, asked here with the script's own program, and the gap release proof."""
    world = patched.copy(tmp_path / "w")
    line, form, reason = NEAR_MISS[case]
    good = world.read("gap/patches.md")
    near = world.commit(world.fork, {"gap/patches.md": with_line(good, line, form.format(
        sha=good.splitlines()[line - 1].split()[-1]))}, "Near miss")
    [rule] = re.findall(r"""bad=\$\(awk '(.+?)' "\$WORK/patches\.before"\)""",
                        (REPO / SCRIPT).read_text(encoding="utf-8"), re.DOTALL)
    found = subprocess.run(["awk", rule, str(world.fork / "gap/patches.md")], env={**world.env(), "LC_ALL": "C"},
                           capture_output=True, text=True, check=True).stdout
    assert found == f"{line} {'path' if reason is PATH_FIRST else 'heading'}\n"
    with pytest.raises(release.ReleaseStop) as refused:
        release.verify_ledger_proof(world.fork, world.r1, near)
    assert str(refused.value) == f"STOP: {reason.format(line=line)}"


def test_a_near_miss_heading_stops_the_import_and_the_fixed_ledger_converges(patched, straight, tmp_path):
    """It stops before the branch exists; after the ledger is fixed on main, the import matches the
    uninterrupted run."""
    world, r2 = patched.copy(tmp_path / "w"), patched.r2
    good = world.read("gap/patches.md")
    world.stray({"gap/patches.md": good.replace("## GL#42", "# GL#42")})
    refs = world.refs(world.fork)

    assert_one_stop(world.run(r2), f"STOP: {NOT_A_HEADING.format(line=6)}{LEDGER}")

    assert world.refs(world.fork) == refs
    assert world.git(world.fork, "status", "--porcelain") == ""
    world.git(world.fork, "switch", "-q", "main")  # Step 0 left FORK detached at origin/main.
    world.stray({"gap/patches.md": good})
    tip = assert_ready(world, world.run(r2), r2)
    # main gained two commits, so the commit ids differ; the content does not.
    assert world.tree(tip) == straight.tree(straight.tip)
    sha = re.compile(r"[0-9a-f]{40}")
    assert sha.sub("<sha>", world.git(world.fork, "show", f"{tip}:gap/patches.md")) == sha.sub(
        "<sha>", straight.git(straight.fork, "show", f"{straight.tip}:gap/patches.md"))
    assert [row.split()[:2] for row in reapplied(world, r2)] == [row.split()[:2] for row in reapplied(straight, r2)]


# -- content, not only paths -----------------------------------------------------

CONTENT_STOP = ("STOP: upstream-owned content differs from the release plus the ledgered gap patches in: {paths}; "
                "ledger the change or revert it on main through an MR, then rerun")
CONTENT_REFUSAL = ("upstream-owned content differs from gap_base plus the ledgered patches in: {paths} "
                   "— ledger every upstream-owned change or revert it on main")


def test_unledgered_changes_on_reapplied_patch_paths_stop_step_7_until_main_reverts_them(world):
    """The path lists match, so only the content proof sees the unledgered lines: one apart from the patch of its
    file, one among the lines that patch's diff shows. Both readers refuse them; after main reverts them, the
    import is READY with exactly the release plus the patch."""
    app, readme = with_line(world.read("src/app.py"), 3, "gap 31"), with_line(world.read("README.md"), 3, "gap 31")
    world.patch(31, {"src/app.py": app, "README.md": readme}, "GL#31\n\nGap-Patch: GL#31\n")
    stray = world.stray({"src/app.py": with_line(app, 15, "unledgered"), "README.md": with_line(readme, 6, "unledgered")})
    with pytest.raises(release.ReleaseStop) as refused:
        release.verify_ledger_proof(world.fork, world.r1, stray)
    assert str(refused.value) == "STOP: " + CONTENT_REFUSAL.format(paths="README.md src/app.py")
    r2 = world.release({"lib/data.txt": world.up_text("lib/data.txt") + "more\n"}, "Release 2")

    assert_one_stop(world.run(r2), CONTENT_STOP.format(paths="README.md src/app.py"))

    # The remedy the STOP names, then the next ordinary run.
    world.git(world.fork, "switch", "-q", "main")
    world.git(world.fork, "revert", "--no-edit", stray)
    world.git(world.fork, "push", "-q", "origin", "main")
    tip = assert_ready(world, world.run(r2), r2)
    assert (world.read("src/app.py"), world.read("README.md")) == (app, readme)
    assert world.drift(r2, tip) == {"src/app.py", "README.md"}


def test_a_patch_on_top_of_an_unledgered_change_stops_step_7(world):
    """A ledgered patch edits a line an unledgered commit changed first. The
    path lists match and the set-aside, merge and re-apply succeed; replayed
    on the release the patch does not apply, and both readers refuse it, until
    main ledgers the earlier change as its own patch, in application order."""
    first = world.stray({"src/app.py": with_line(world.read("src/app.py"), 5, "unledgered 5")})
    p91 = world.patch(91, {"src/app.py": with_line(world.read("src/app.py"), 5, "gap 91")}, "GL#91\n\nGap-Patch: GL#91\n")
    with pytest.raises(release.ReleaseStop) as refused:
        release.verify_ledger_proof(world.fork, world.r1, "origin/main")
    assert str(refused.value) == (f"STOP: gap patch {p91} does not apply to gap_base plus the ledgered patches before "
                                  "it — an unledgered change on main touches its paths: src/app.py")
    r2 = world.release({"README.md": world.up_text("README.md") + "more\n"}, "Release 2")

    stopped = world.run(r2)

    [row] = reapplied(world, r2)
    assert_one_stop(stopped, f"STOP: gap patch {row.split()[3]} does not apply to the release plus the ledgered gap "
                             "patches before it (output above), so an unledgered change on main touches its paths: "
                             "src/app.py; ledger the change or revert it on main through an MR, then rerun")

    world.git(world.fork, "switch", "-q", "main")
    world.stray({"gap/patches.md": TITLE + f"## GL#90 {first}\n- path: src/app.py\n## GL#91 {p91}\n- path: src/app.py\n"})
    assert release.verify_ledger_proof(world.fork, world.r1, "origin/main") == ["src/app.py"]


def test_patches_from_one_base_on_repeated_stanzas_pass_both_readers(world):
    """Two gap patches branched from one commit, merged cleanly: one adds a
    stanza at the top, the other edits stanza 2. The gap release proof accepts
    main as git merged it, and the import of the next release agrees."""
    fork = world.git(world.fork, "rev-parse", "HEAD").strip()
    top, edited = STANZA.replace("name: x", "name: y"), STANZA.replace("b: 2", "b: 20")
    world.git(world.fork, "switch", "-q", "-c", "one", fork)
    p61 = world.commit(world.fork, {"s.yaml": "title: gap\n" + top + STANZA * 3}, "GL#61\n\nGap-Patch: GL#61\n")
    world.git(world.fork, "switch", "-q", "-c", "two", fork)
    p62 = world.commit(world.fork, {"s.yaml": "title: base\n" + STANZA + edited + STANZA}, "GL#62\n\nGap-Patch: GL#62\n")
    world.git(world.fork, "switch", "-q", "main")
    world.git(world.fork, "merge", "-q", "--no-ff", "-m", "Merge GL#61", "one")
    world.git(world.fork, "merge", "-q", "--no-ff", "-m", "Merge GL#62", "two")
    merged = "title: gap\n" + top + STANZA + edited + STANZA
    assert world.read("s.yaml") == merged
    world.commit(world.fork, {"gap/patches.md": TITLE + f"## GL#61 {p61}\n- path: s.yaml\n## GL#62 {p62}\n- path: s.yaml\n"},
                 "Ledger GL#61 and GL#62")
    world.git(world.fork, "push", "-q", "origin", "main")

    assert release.verify_ledger_proof(world.fork, world.r1, "origin/main") == ["s.yaml"]
    r2 = world.release({"README.md": world.up_text("README.md") + "more\n"}, "Release 2")
    tip = assert_ready(world, world.run(r2), r2)
    assert world.git(world.fork, "show", f"{tip}:s.yaml") == merged


# -- round trips -----------------------------------------------------------------

def test_names_ledger_text_and_messages_round_trip_exactly(forked, tmp_path):
    world = forked.copy(tmp_path / "it's $HOME & more")
    odd = "Fix \"quoted\" & $HOME \\ back\\\\slash 'single' — ünïcödé  two  spaces"
    message = f"{odd}\n\n#not a comment\ntrailing spaces   \n\tindented\n\nGap-Patch: GL#51\n"
    free = f"Title: {odd}  \nNotes: *star* [x](y) ~tilde $(echo never) `run`\n\n"
    p51 = world.patch(51, {"docs/with space.md": "gap\n", "src/ünï.py": "gap\n"}, message, free)
    p52 = world.patch(52, {"README.md": with_line(world.read("README.md"), 3, "gap 52")},
                      "GL#52 set aside\n\nGap-Patch: GL#52\n")
    r2 = world.release({"README.md": with_line(world.up_text("README.md"), 3, "upstream 3")}, "Release 2")

    result = world.run(r2)

    tip = assert_ready(world, result, r2)
    [row, aside] = reapplied(world, r2)
    assert row.split()[:3] == ["reapplied", "GL#51", p51] and aside == f"set-aside GL#52 {p52}"
    copy = row.split()[3]
    assert world.message(copy) == world.message(p51) == message.encode()
    assert world.read("gap/patches.md") == (
        TITLE + f"## GL#51 {copy}\n- path: docs/with space.md\n- path: src/ünï.py\n{free}")
    assert world.drift(r2, tip) == {"docs/with space.md", "src/ünï.py"}

    push = result.stdout.splitlines()[-2].strip()
    assert shlex.split(push) == ["git", "-C", str(world.fork), "push", "origin", f"import/{r2}"]
    subprocess.run(["sh", "-c", push], env=world.env(), check=True, capture_output=True)
    assert world.git(world.bare, "rev-parse", f"refs/heads/import/{r2}").strip() == tip

    after_push = world.run(r2)
    assert_one_stop(after_push, f"STOP: import/{r2} is already pushed to origin; never rerun after the push: "
                                "fix forward with new commits on its MR branch")
    assert world.git(world.fork, "rev-parse", f"import/{r2}").strip() == tip


# -- only an upstream release is imported --------------------------------------

BUNDLE_KEY = ("bundle pubkey does not match SNEAKERNET_TRUSTED_PUB, the release trust anchor for the bundle's origin "
              "(upstream)")
SAME_KEY = "release trust anchors SNEAKERNET_TRUSTED_PUB and SNEAKERNET_GAP_TRUSTED_PUB hold the same key"
GAP_NOT_A_FILE = "release trust anchor SNEAKERNET_GAP_TRUSTED_PUB is not a readable file"
# What the operator set wrongly: (the bundle's signer and origin, the two anchors, the FAIL line, the STOP).
ANCHORS = {
    "gap-release": ("gap", "gap", "up", "gap", "the bundle's release origin (gap) is not accepted here (accepted: upstream)",
                    NOT_UPSTREAM),
    "gap-key-in-both-roles": ("gap", "upstream", "gap", "gap", SAME_KEY, NOT_SIGNED),
    "gap-key-in-both-roles-der": ("gap", "upstream", "gap", "der", SAME_KEY, NOT_SIGNED),
    "swapped-anchors": ("upstream", "upstream", "gap", "up", BUNDLE_KEY, NOT_SIGNED),
    "gap-anchor-is-a-link": ("upstream", "upstream", "up", "link",
                             "release trust anchor SNEAKERNET_GAP_TRUSTED_PUB is a link", NOT_SIGNED),
    "gap-anchor-is-a-directory": ("upstream", "upstream", "up", "directory", GAP_NOT_A_FILE, NOT_SIGNED),
    "gap-anchor-missing": ("upstream", "upstream", "up", "absent", GAP_NOT_A_FILE, NOT_SIGNED),
}


def _both_anchors(world: World, trusted: str = "up", gap: str = "gap") -> dict[str, str | None]:
    trust = world.anchor.parent
    shutil.copy(gap_release_anchor(), trust / "gap.pub")
    places = {"up": world.anchor, "gap": trust / "gap.pub", "der": trust / "gap.der", "link": trust / "link.pub",
              "directory": trust, "absent": trust / "absent.pub"}
    subprocess.run(["openssl", "pkey", "-pubin", "-in", str(places["gap"]), "-outform", "DER", "-out", str(places["der"])],
                   check=True, capture_output=True)
    places["link"].symlink_to(places["gap"])
    return {"SNEAKERNET_TRUSTED_PUB": str(places[trusted]), "SNEAKERNET_GAP_TRUSTED_PUB": str(places[gap])}


@pytest.mark.parametrize("case", ANCHORS)
def test_step_1_applies_every_anchor_rule_of_the_live_guard(patched, tmp_path, case):
    """Step 1 asks the live stages' own guard (check_manifest_chain) and keeps SNEAKERNET_GAP_TRUSTED_PUB set.
    Counterexample: both variables at the gap key and a gap-signed bundle that claims origin: upstream."""
    world = patched.copy(tmp_path / "w")
    signer, origin, trusted, gap, fail, stop = ANCHORS[case]
    world.bundle(world.r2, signer=signer, origin=origin)
    fork_refs, bare_refs = world.refs(world.fork), world.refs(world.bare)

    stopped = world.run(world.r2, extra=_both_anchors(world, trusted, gap))

    assert_one_stop(stopped, stop)
    assert f"FAIL: {fail}" in stopped.stdout
    assert (world.refs(world.fork), world.refs(world.bare)) == (fork_refs, bare_refs)


def test_a_gap_signed_bundle_is_refused_and_the_upstream_signed_one_imports_with_both_anchors_set(
        patched, straight, tmp_path):
    world = patched.copy(tmp_path / "w")
    anchors = _both_anchors(world)
    world.bundle(world.r2, signer="gap")

    stopped = world.run(world.r2, extra=anchors)

    assert_one_stop(stopped, NOT_SIGNED)
    assert f"FAIL: {BUNDLE_KEY}" in stopped.stdout
    world.bundle(world.r2)  # The same release, signed by the upstream key.
    assert assert_ready(world, world.run(world.r2, extra=anchors), world.r2) == straight.tip
