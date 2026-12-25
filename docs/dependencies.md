# Controlled Python dependency profiles

Which Python packages this project may use, how to install them without the internet, and how to change one. Every package is
fixed by version and sha256; nothing is built from source, and nothing falls back to a public index.

**Supported:** Linux x86_64 with glibc 2.34 or later, CPython 3.14 with the GIL, the experimental JIT off. The tools refuse
everything else. The locks are `locks/cp314-linux-x86_64.json` and three files that belong to it:

| Profile | File | Used by |
|---|---|---|
| runtime | `requirements.lock.txt` | both application images |
| dev | `requirements.dev.lock.txt` | local work, GitHub and GitLab; it holds the other two and the test tools |
| build | `requirements.build.lock.txt` | the build tools of the project |

Prepare environments and check them with separate commands: a check never installs or repairs anything.

```sh
# Connected, explicit local preparation. No source build or dependency resolution.
sh scripts/tools/run-task.sh dev:setup
# Offline, explicit preparation into a directory owned by this checkout.
python3.14 scripts/prepare_python.py --venv .venv --wheelhouse /approved/dev-wheels
# Read-only verification; no package index, service call or installation.
.venv/bin/python scripts/dependency_lock.py installed --profile dev --project
# Connected runtime wheel acquisition, then offline byte verification.
sh scripts/tools/run-task.sh artifacts:wheelhouse
.venv/bin/python scripts/dependency_lock.py wheelhouse --profile runtime --directory bundles/wheelhouse
```

- **A wheel folder must hold exactly the wheels of its profile,** so keep one for runtime and one for dev. Only `dev:setup`
  accepts others beside them; it names them and leaves them alone.
- **A run that failed leaves no half-made environment** that it created itself. Run the same command again. To change the
  profile, use a new environment.
- **Downloads** go one at a time; with `--connected`, `--download-workers N` takes up to 16 at the same time.- **From an internal index:** `--internal-index` with an HTTPS address in `PIP_INDEX_URL`. It takes only packages whose hash
  is approved, and needs the pip of the dev lock in that interpreter. Never put the address or its login into Git.

**In the gap** the dev packages come installed in the dev kit's image. Make a small environment on top of it, with the image's
own `python3`:

```sh
python3 scripts/prepare_python.py --kit --venv .venv
```

If the locks of the checkout are not those of the image, it refuses and names the kit to ask for (`mfr-devkit-<key>`).

## Installed image and release inventory

Both images check the wheels, install them without network, and compare what is installed with the lock. `pack.sh` then reads
each finished image without running it, and stops before signing when a package is missing, extra or not recorded. `sbom.json`
holds what it found. That covers Python packages only: it is no report on weaknesses of the operating system, and licences
have [their own record](licensing.md).

**Keep the package step the first one on the base image, word for word the same in both Containerfiles.** Then both images,
and all releases with the same locks and base, share one package layer that the registry and each node store once. A copied
file or a `RUN` before it, or a file with the time of the build, gives every release a large layer of its own.

To compare the files of two images without running them:

```sh
python3 -I tests/helpers_image_tree.py BASELINE CANDIDATE [--removed PATH] [--skip PATH]
```

Exit code 0: no difference; 1: a difference, which it prints; 2: an image could not be read. Times are not compared.

## Packages that move together

| Change together | Why, and what to check |
|---|---|
| `certifi`, `pip` and the CA store of the base image | Each holds a list of trusted authorities. Compare the lists, not the versions, and again at each new base image. With `GATEWAY_CA_CONFIGMAP` set the gateway is checked against the site's file instead |
| `fastembed` and `pillow` | FastEmbed limits the Pillow version. Compare the BM25 vectors of a fixed text before and after |
| All nine `opentelemetry-*` packages | They fix each other's versions exactly |
| `pymupdf` | [Compare the extracted text](#a-new-pymupdf-version-compare-the-extracted-text) |

## Reproduce, refresh and roll back

A refresh is a pull request of its own, made on a connected host. Never edit one requirements file alone, and never repair a
failed check by writing its expected list anew.

1. **Reproduce the present locks** without changing the environment:

```sh
mkdir -p /tmp/lock-reports
for profile in runtime dev build; do
  case "$profile" in
    runtime) requirement=requirements.lock.txt ;;
    dev) requirement=requirements.dev.lock.txt ;;
    build) requirement=requirements.build.lock.txt ;;
  esac
  .venv/bin/python -m pip --isolated install --dry-run --ignore-installed \
    --only-binary=:all: --require-hashes -r "$requirement" \
    --report "/tmp/lock-reports/$profile.json"
done
.venv/bin/python scripts/dependency_lock.py generate --reports /tmp/lock-reports
```

2. **Resolve the change** in the same way with the reviewed new constraint. Keep all other versions, and generate all profiles
   together. Read every changed version, hash and origin. Keep the constraint and the reports for the pull request.
3. **Run the check below** and put its command, exit code and receipt into the pull request.
4. **Before the approval:** install into two clean environments and compare them; try a missing, a changed and a wrong wheel;
   build both images without network; and do what [live-stack](live-stack.md#verification-minimums) asks. Record security
   notices and [licences](licensing.md#refresh) too: a hash proves neither.
5. **Keep the previous release whole:** source, locks, wheels, tools, images, the BM25 files and the signed bundle. To go
   back, select that complete release. Never use an old image or wheel folder with a new lock.

### A new PyMuPDF version: compare the extracted text

PyMuPDF decides the text that the ingest stores, and nothing in the stored text names its version. After a new version alone,
the ingest therefore skips every stored document as current, and later documents can be read differently.

So parse the same documents with the old and the new version, and compare page texts, outlines and chunks. Report counts only,
never text. If anything differs, the release needs a new ingest of the whole corpus (`INGEST_REINGEST=true`), and its release
note says so. If the last build was itself forced, run one ordinary ingest first: a second forced run right after it can take
the stored documents as done.

### Offline candidate-lock check (required before approval)

```sh
sh scripts/tools/run-task.sh qa:deps \
  WHEELHOUSE=/approved/dev-wheels PY=.venv/bin/python
```

It checks the wheels, installs the dev profile from them into an environment that it deletes again, and runs the tests that
depend on the locks. `WHEELHOUSE` is the folder with the new wheels. `PY` is only the interpreter to start from; in a worktree
without `.venv` name another one. Set `TMPDIR` to a folder on a disk: a small memory file system is too small for the install.
