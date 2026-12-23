#!/bin/sh
# What a GitLab job needs from the site, checked at once (.gitlab-ci.yml, stage "setup").
#
#   sh scripts/gitlab_setup.sh check           every variable, file and setting; names all faults, each with its fix
#   sh scripts/gitlab_setup.sh services        Qdrant and OpenObserve answer and can write
#   sh scripts/gitlab_setup.sh pytest-options  only the refusal of ambient pytest options (test, load, agent-probes)
#
# By hand: export the project variables in the dev kit image and run "check" in the checkout. It
# reads only; its one network use is the fetch of the default branch, and only inside a branch pipeline.
# Variable values are never printed. Exit 0: nothing to fix. 1: something to fix. 2: wrong use.
# A job whose pod cannot start never gets here: docs/runbooks/gitlab-pipeline.md starts with those.
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT"
GUIDE=docs/runbooks/gitlab-pipeline.md
KIT_LOCKS=/opt/devkit/locks
FAULTS=""
COUNT=0

# $1 = what is wrong, $2 = the fix in one sentence.
fault() {
    COUNT=$((COUNT + 1))
    FAULTS="$FAULTS
$COUNT. $1
   Fix: $2"
}

report() {  # $1 = what was checked
    if [ "$COUNT" -eq 0 ]; then
        echo "OK: $1: nothing to fix."
        return 0
    fi
    {
        echo "FAIL: $1: $COUNT to fix.$FAULTS"
        echo
        echo "What you see, the cause and the fix: $GUIDE"
    } >&2
    return 1
}

# The first line of a checker's output, without its "FAIL: " or program prefix.
first_line() { printf '%s\n' "$1" | sed -n '1s/^FAIL: //p; 1q' | grep . || printf '%s\n' "$1" | sed -n 1p; }

check_pytest_options() {
    if [ -n "${PYTEST_ADDOPTS:-}" ] || [ -n "${PYTEST_PLUGINS:-}" ]; then
        fault "PYTEST_ADDOPTS or PYTEST_PLUGINS is set; it would narrow the tests that GitHub runs whole." \
            "delete that project, group or pipeline variable."
    fi
}

check_variables() {
    case "${CI_APPROVED_REGISTRY:-}" in
        "") fault "CI_APPROVED_REGISTRY is not set." \
                "set the project variable to the registry path the jobs pull from, <registry>/<path>, not protected." ;;
        *://*|*/|*@*|*[[:space:]]*) fault "CI_APPROVED_REGISTRY is not a plain <registry>/<path>." \
                "write it without https://, without a slash at the end and without a tag or digest." ;;
    esac
    for _name in CI_QDRANT_IMAGE CI_OPENOBSERVE_IMAGE; do
        eval "_value=\${$_name:-}"
        [ -n "$_value" ] || continue
        printf '%s\n' "$_value" | grep -Eqx '[^@[:space:]]+@sha256:[0-9a-f]{64}' ||
            fault "$_name does not name an image by digest (<registry>/<path>@sha256:<64 hex>)." \
                "delete the project variable, or set the line that sh scripts/airgap/ci_service_images.sh prints on the bastion."
    done
    [ -z "${CI_HELM_ARCHIVE:-}" ] ||
        fault "CI_HELM_ARCHIVE is retired: Helm now comes from the dev kit job image (scripts/devkit/link-tools.sh)." \
            "delete the CI_HELM_ARCHIVE project variable."
    check_pytest_options
    if [ -n "${CI_COMMIT_TAG:-}" ] && [ "${CI_COMMIT_REF_PROTECTED:-}" != true ]; then
        fault "tag ${CI_COMMIT_TAG} is not a protected tag; a release pipeline is built only from a protected (immutable) tag." \
            "protect the tag pattern in Settings > Repository > Protected tags, then run the pipeline again."
    fi
}

check_kit() {
    if [ ! -d "$KIT_LOCKS" ]; then
        fault "the job image is not the dev kit image (no /opt/devkit/locks)." \
            "delete the project variable CI_PYTHON_IMAGE, so that jobs run on the kit scripts/tools/devkit-pin.txt names."
        return
    fi
    _out=$(python3 -I - "$KIT_LOCKS" 2>&1 <<'EOF'
import sys
from pathlib import Path

sys.path.insert(0, 'scripts')
import prepare_python

try:
    prepare_python.check_kit(Path('.'), Path(sys.argv[1]).parent)
except prepare_python.locks.LockError as error:
    raise SystemExit(str(error))
EOF
    ) || fault "$(printf '%s\n' "$_out" | tail -n 1)" \
        "install that kit under CI_APPROVED_REGISTRY (scripts/devkit/install.sh) and delete the project variable CI_PYTHON_IMAGE."
}

VOLUME_FIX="fill the runner's read-only volume once ($GUIDE, section 3) and set the project variable to the path inside the job"

check_files() {
    if [ -z "${CI_TASK_ARCHIVE:-}" ]; then
        fault "CI_TASK_ARCHIVE is not set: five jobs need the pinned Task archive." "$VOLUME_FIX."
    elif [ ! -f "$CI_TASK_ARCHIVE" ] || [ ! -r "$CI_TASK_ARCHIVE" ]; then
        fault "CI_TASK_ARCHIVE names no readable file inside the job." "$VOLUME_FIX."
    elif ! (. scripts/tools/task-artifact.sh
            task_read_pin scripts/tools/task-pin.txt
            task_verify_archive "$CI_TASK_ARCHIVE") >/dev/null 2>&1; then
        fault "the CI_TASK_ARCHIVE file is not the archive scripts/tools/task-pin.txt pins." \
            "copy task_linux_amd64.tar.gz of this release's bundle to the volume again ($GUIDE, section 3)."
    fi
    if [ -z "${CI_BM25_CACHE_DIR:-}" ]; then
        fault "CI_BM25_CACHE_DIR is not set: the sim job needs the offline BM25 cache." "$VOLUME_FIX."
    elif [ ! -d "$CI_BM25_CACHE_DIR" ]; then
        fault "CI_BM25_CACHE_DIR names no directory inside the job." "$VOLUME_FIX."
    elif ! python3 -I scripts/fetch_bm25_weights.py --out "$CI_BM25_CACHE_DIR" \
            --verify-manifest bm25-weights.sha256 --verify-only >/dev/null 2>&1; then
        fault "the CI_BM25_CACHE_DIR directory is not the BM25 cache that bm25-weights.sha256 pins." \
            "remove the old folder bm25 from the runner's volume, then copy /opt/bm25 of this release's agent image there; step 2 of $GUIDE, section 3 does both."
    fi
}

check_repository() {
    if ! _out=$( python3 -I scripts/gap_codeowners.py check 2>&1 ); then
        if [ ! -e .gitlab/CODEOWNERS ]; then
            fault ".gitlab/CODEOWNERS is missing: a release never brings it, the fork writes its own." \
                "run python3 -I scripts/gap_codeowners.py write --group @GROUP --approver @USER with your GitLab group and approver, then commit the file."
        else
            fault "$(first_line "$_out")" \
                "run python3 -I scripts/gap_codeowners.py check and do what it prints; after an import that is refresh, then a commit."
        fi
    else
        printf '%s\n' "$_out"  # its OK, and that GitLab may not enforce the file
    fi
    # The select job of a branch pipeline compares the branch with the default branch.
    [ -n "${CI_COMMIT_BRANCH:-}" ] && [ -n "${CI_DEFAULT_BRANCH:-}" ] && [ -n "${CI_COMMIT_SHA:-}" ] || return 0
    if ! git fetch -q --no-tags origin \
            "+refs/heads/${CI_DEFAULT_BRANCH}:refs/remotes/origin/${CI_DEFAULT_BRANCH}" >/dev/null 2>&1; then
        fault "the default branch cannot be fetched from GitLab." \
            "check in Settings > Repository that the default branch exists, and that the clone at the top of this log worked."
    elif ! git merge-base "refs/remotes/origin/${CI_DEFAULT_BRANCH}" "$CI_COMMIT_SHA" >/dev/null 2>&1; then
        fault "this branch shares no history with the default branch." \
            "import releases with sh scripts/gap/import_release.sh, which keeps the history; never upload the files as a new commit."
    fi
}

# $1 = URL. Prints the body; a site proxy never sees the request.
get() { curl -fsS --noproxy '*' --max-time 5 "$1" 2>/dev/null; }

# $1 = URL. Waits at most MFR_SERVICE_WAIT seconds.
answers() {
    _left=${MFR_SERVICE_WAIT:-60}
    while ! get "$1" >/dev/null; do
        [ "$_left" -gt 0 ] || return 1
        _left=$((_left - 2))
        sleep 2
    done
}

LOG_FIX="read the container's log: set the pipeline variable CI_DEBUG_SERVICES=true for one run ($GUIDE, section 4)"

check_services() {
    _qdrant=${QDRANT_SIM_URL:-http://qdrant:6333}
    _pinned=$(sed -n 's/^docker\.io\/qdrant\/qdrant:v\([0-9.]*\)-.*/\1/p' images.txt)
    if ! answers "$_qdrant/readyz"; then
        fault "Qdrant does not answer: its container stopped or could not write its data." "$LOG_FIX."
    else
        case "$(get "$_qdrant/")" in
            *"\"version\":\"$_pinned\""*) ;;
            *) fault "the Qdrant service is not version $_pinned, which images.txt pins." \
                "set CI_QDRANT_IMAGE to the line that sh scripts/airgap/ci_service_images.sh prints on the bastion, or delete it." ;;
        esac
        _probe="$_qdrant/collections/mfr-setup-${CI_JOB_ID:-$$}"
        curl -fsS --noproxy '*' --max-time 20 -o /dev/null -X PUT -H 'Content-Type: application/json' \
            -d '{"vectors":{"size":4,"distance":"Cosine"}}' "$_probe" 2>/dev/null ||
            fault "Qdrant answers but cannot create a collection." "$LOG_FIX."
        curl -fsS --noproxy '*' --max-time 20 -o /dev/null -X DELETE "$_probe" 2>/dev/null || :
    fi
    answers "${OPENOBSERVE_PROBE_URL:-http://openobserve:5080}/healthz" ||
        fault "OpenObserve does not answer: its container stopped or could not write its data." "$LOG_FIX."
}

case "${1:-}" in
    check)
        check_variables
        check_kit
        check_files
        check_repository
        report "the set-up of this GitLab project and its runner" ;;
    services)
        check_services
        report "the service containers" ;;
    pytest-options)
        check_pytest_options
        [ "$COUNT" -eq 0 ] || report "the pytest options" ;;
    *)
        echo "usage: sh scripts/gitlab_setup.sh check|services|pytest-options" >&2
        exit 2 ;;
esac
