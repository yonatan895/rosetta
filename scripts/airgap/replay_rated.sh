#!/bin/sh
# Ask badly rated questions again on the running build and show what changed
# (docs/deploy.md#feedback-replay).
#
#   [CASE=<answer reference>] [LIMIT=<n>] [ANSWERS=screen|<new file>] sh scripts/airgap/replay_rated.sh
#
# Without CASE: every answer rated bad, the newest LIMIT (20) of them. The cases go from the feedback
# store's pod to the agent's pod through this shell and are kept in neither. In the agent's pod
# `python3 -m rosetta.feedback.replay` answers each twice with the pod's own configuration: from the
# excerpts of then, and with its own search. It stores nothing and reads no live source. It needs exec
# on the namespace, and costs at least two answers of the model for each case, on the agent's own key.
#
# The report holds no text. ANSWERS also gives the question, the comment and the old and new answers,
# for one person to read: "screen" on this terminal only, a path in a new file of mode 0600 outside
# any git work tree, which you delete when done.
# Exit codes: 0 every case was asked, 1 a call failed, 2 refused.

set -eu

. "$(dirname -- "$0")/common.sh"

refuse_retired_keys
resolve_aliases
require_env NAMESPACE
KC=${KC:-$(kc)}
CASE=${CASE:-}
LIMIT=${LIMIT:-20}
ANSWERS=${ANSWERS:-}

refused() {
    echo "replay_rated: refused: $1; nothing was run" >&2
    exit 2
}

case "$CASE" in
    *[!0-9a-f]*) refused "CASE must be an answer reference (12 of 0-9 a-f)" ;;
esac
[ -z "$CASE" ] || [ "${#CASE}" -eq 12 ] || refused "CASE must be an answer reference (12 of 0-9 a-f)"
case "$LIMIT" in
    ''|0*|*[!0-9]*|????*) refused "LIMIT must be a number from 1 to 999" ;;
esac

case "$ANSWERS" in
    '') ;;
    screen) [ -t 1 ] || refused "ANSWERS=screen needs a terminal; name a new file instead" ;;
    *)
        [ ! -e "$ANSWERS" ] && [ ! -L "$ANSWERS" ] || refused "the file of ANSWERS exists already"
        dir=$(cd -- "$(dirname -- "$ANSWERS")" 2>/dev/null && pwd -P) || refused "the directory of ANSWERS does not exist"
        while :; do
            [ ! -e "$dir/.git" ] || refused "the file of ANSWERS would be inside a git work tree"
            [ "$dir" != / ] || break
            dir=$(dirname -- "$dir")
        done
        ;;
esac

if [ -n "$CASE" ]; then set -- --request-id "$CASE"; else set -- --rated bad; fi
export_cases() {
    $KC -n "$NAMESPACE" exec rag-feedback-0 -- python3 -m rosetta.feedback.exchange export \
        --db /data/feedback.sqlite3 --out - --with-replay "$@"
}
replay() {
    $KC -n "$NAMESPACE" exec -i deploy/rag-agent -- python3 -m rosetta.feedback.replay --in - --limit "$LIMIT" "$@"
}

if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    echo "[dryrun] read-only: $KC -n $NAMESPACE exec rag-feedback-0 -- python3 -m rosetta.feedback.exchange export --db /data/feedback.sqlite3 --out - --with-replay $*"
    echo "[dryrun] read-only: $KC -n $NAMESPACE exec -i deploy/rag-agent -- python3 -m rosetta.feedback.replay --in - --limit $LIMIT${ANSWERS:+ --answers}"
    exit 0
fi

# The status of a pipeline is that of its last command: an export that failed gives the replay nothing
# to read, which it refuses.
case "$ANSWERS" in
    '') export_cases "$@" | replay ;;
    screen) export_cases "$@" | replay --answers ;;
    *)
        umask 077
        set -C
        : > "$ANSWERS"
        rc=0
        export_cases "$@" | replay --answers >> "$ANSWERS" || rc=$?
        [ -s "$ANSWERS" ] || rm -f -- "$ANSWERS"
        exit "$rc"
        ;;
esac
