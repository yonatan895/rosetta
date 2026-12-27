#!/bin/sh
# The operator's look at the jobs of one z/OS test system (docs/deploy.md#zos-jobs).
#
#   CONNECTOR=<its name in the systems file> CHECK=jcl [KIND=assemble|disassemble|dump|program] sh scripts/airgap/zos_jobs.sh
#   CONNECTOR=<its name in the systems file> CHECK=self-test sh scripts/airgap/zos_jobs.sh
#
# jcl prints the finished job as z/OS would get it, with an example id, and sends nothing. self-test writes, reads and deletes one
# data set under the prefix, runs one job that copies a line, reads its output and deletes it, and prints one line for each stage.
# Where a model writes programs, it also writes their store, asks the model for one word, and runs a program of ours in each language.
# Both run in the connector's pod, which has the z/OS password; this shell never sees it. It needs exec on the namespace.
# Exit codes: 0 done, 1 a stage failed, 2 refused or no answer.

set -eu

. "$(dirname -- "$0")/common.sh"

refuse_retired_keys
resolve_aliases
require_env NAMESPACE
KC=${KC:-$(kc)}
CONNECTOR=${CONNECTOR:-}
CHECK=${CHECK:-}
KIND=${KIND:-assemble}

refused() {
    echo "zos_jobs: refused: $1; nothing was run" >&2
    exit 2
}

case "$CONNECTOR" in
    ''|*[!a-z0-9-]*) refused "CONNECTOR must be the name of an entry in the systems file" ;;
esac
case "$KIND" in
    assemble|disassemble|dump|program) ;;
    *) refused "KIND must be assemble, disassemble, dump or program" ;;
esac
case "$CHECK" in
    jcl) set -- jcl "$KIND" ;;
    self-test) set -- self-test ;;
    *) refused "CHECK must be jcl or self-test" ;;
esac

set -- -n "$NAMESPACE" exec "deploy/rag-mcp-ftp-$CONNECTOR" -- python3 -m rosetta.zos_jobs.operate "$@"
if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    echo "[dryrun] $KC $*"
    exit 0
fi
$KC "$@"
