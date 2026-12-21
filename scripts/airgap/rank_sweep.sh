#!/bin/sh
# Compare rerank depths, caps and blends at the site by ranking alone: no model writes an answer.
# Started by a person; nothing schedules it and no deploy starts it (docs/eval.md#rank-sweep).
#
#   sh scripts/airgap/rank_sweep.sh --generated [OPTIONS]
#   sh scripts/airgap/rank_sweep.sh --questions FILE --state FILE [OPTIONS]
#
# --generated reads the questions the scheduled evaluation stored on its claim. It creates one
# Job, rag-site-eval-ranksweep-<UTC>, from cronjob/rag-site-eval with the sweep's command,
# prints its name and returns; the summary is in its log. The questions and the state never
# leave the claim (/lab/rank-sweep, mode 0600). It needs SITE_EVAL_ENABLED=true.
#
# --questions sends the operator's own JSONL to one agent pod (exec deploy/rag-agent) on stdin
# and creates no cluster object. Each line is {"question": ..., "chunk_id": ...} or
# {"question": ..., "doc_id": ..., "page": PDF page from 1 | "page_label": printed page}.
# --state is where finished scores are kept on this host (mode 0600, digests and numbers only):
# the same command run again resumes from it. Both files stay outside every git work tree, and
# the frozen holdout is refused.
#
# Both run shipped code with the pod's read-only Qdrant key, embedder and reranker, write nothing to
# the corpus and apply nothing. RERANK_ENABLED may be off; RERANK_BASE_URL and RERANK_MODEL
# must be set. Both refuse while an ingest or generations Job is unfinished (a warning when the
# Jobs cannot be read). The summary goes to stderr or the Job's log: counts, rates and setting
# ids, never a question, a passage or a document name.
#
# OPTIONS (the defaults are the module's): --depths, --per-page, --per-doc, --alphas LIST;
# --max-questions N; --pause SECONDS; --max-requests N; --minutes N; --stop-after N.
# Exit codes with --questions: 0 complete, 1 stopped early (run again to resume), 2 refused,
# 3 an unexpected error.

set -eu

. "$(dirname -- "$0")/common.sh"

# First, as in every stage: a retired key, or a tunable named on the Task command line.
refuse_retired_keys

usage="usage: $0 --generated | --questions FILE --state FILE [--depths|--per-page|--per-doc|--alphas LIST] [--max-questions|--max-requests|--minutes|--stop-after N] [--pause SECONDS] [--help|-h]"
bad_usage() {
    echo "FAIL: $1; $usage" >&2
    exit 2
}
GENERATED=""
QUESTIONS=""
STATE=""
MINUTES=120
OPTIONS=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --generated) GENERATED=1; shift ;;
        --questions|--state)
            [ "$#" -ge 2 ] && [ -n "$2" ] || bad_usage "$1 needs a file"
            if [ "$1" = --questions ]; then QUESTIONS=$2; else STATE=$2; fi
            shift 2
            ;;
        --depths|--per-page|--per-doc|--alphas|--max-questions|--pause|--max-requests|--minutes|--stop-after)
            [ "$#" -ge 2 ] || bad_usage "$1 needs a value"
            # Digits, points and commas only, so the words below split safely; the module
            # checks the ranges.
            case "$2" in ""|*[!0-9.,]*) bad_usage "$1 takes numbers (lists joined by commas)" ;; esac
            if [ "$1" = --minutes ]; then
                case "$2" in 0*|*[!0-9]*|????*) bad_usage "--minutes is 1 to 720" ;; esac
                [ "$2" -le 720 ] || bad_usage "--minutes is 1 to 720"
                MINUTES=$2
            fi
            OPTIONS="$OPTIONS $1 $2"
            shift 2
            ;;
        --help|-h) echo "$usage"; exit 0 ;;
        *) bad_usage "unknown argument" ;;
    esac
done
if [ -n "$GENERATED" ]; then
    [ -z "$QUESTIONS$STATE" ] || bad_usage "--generated takes no --questions or --state"
else
    [ -n "$QUESTIONS" ] && [ -n "$STATE" ] || bad_usage "give --generated, or --questions with --state"
fi

# A private file's place: an existing directory outside every git work tree (this checkout too).
outside_git() {
    _og_dir=$(cd -- "$(dirname -- "$1")" 2>/dev/null && pwd -P) || return 1
    while :; do
        [ ! -e "$_og_dir/.git" ] || return 1
        [ "$_og_dir" != / ] || break
        _og_dir=$(dirname -- "$_og_dir")
    done
    unset _og_dir
}
if [ -z "$GENERATED" ]; then
    [ -f "$QUESTIONS" ] && [ -r "$QUESTIONS" ] || bad_usage "--questions is not a readable file"
    for _name in "$QUESTIONS" "$(readlink -f -- "$QUESTIONS")"; do
        case "$(basename -- "$_name" | tr '[:upper:]' '[:lower:]')" in
            holdout*) bad_usage "the frozen holdout is never swept" ;;
        esac
        outside_git "$_name" || bad_usage "--questions must be outside every git work tree"
    done
    case "$(LC_ALL=C ls -Lld -- "$QUESTIONS")" in
        -???------*) ;;
        *) bad_usage "--questions must be private (chmod 600)" ;;
    esac
    [ ! -L "$STATE" ] || bad_usage "--state must not be a symbolic link"
    [ ! -e "$STATE" ] || [ -f "$STATE" ] || bad_usage "--state is not a regular file"
    outside_git "$STATE" || bad_usage "--state needs an existing directory outside every git work tree"
    [ ! "$STATE" -ef "$QUESTIONS" ] || bad_usage "--state and --questions are the same file"
fi

resolve_aliases
require_env NAMESPACE
require_kc
KC=${KC:-$(kc)}
APP=rag-site-eval

if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    echo "[dryrun] refuse while job/ingest or job/generations is unfinished"
    if [ -n "$GENERATED" ]; then
        echo "[dryrun] $KC -n $NAMESPACE create -f - (one Job from cronjob/$APP: python3 -m rosetta.eval.rank_sweep --root /lab$OPTIONS)"
    else
        echo "[dryrun] $KC -n $NAMESPACE exec -i deploy/rag-agent -c agent -- python3 -m rosetta.eval.rank_sweep --stdin$OPTIONS"
    fi
    exit 0
fi

# job|Type=Status,... per line; a Job with neither Complete=True nor Failed=True is unfinished.
JOB_STATES='jsonpath={range .items[*]}{.metadata.name}{"|"}{range .status.conditions[*]}{.type}{"="}{.status}{","}{end}{"\n"}{end}'
unfinished() {
    grep -v -e '^$' -e 'Complete=True' -e 'Failed=True' | grep -q "$@"
}
if _jobs=$($KC -n "$NAMESPACE" get jobs --request-timeout=30s -o "$JOB_STATES" 2>/dev/null); then
    if printf '%s\n' "$_jobs" | unfinished -e '^ingest|' -e '^generations|'; then
        echo "FAIL: an ingest or generations Job in namespace $NAMESPACE has not finished; run the sweep after it ends; nothing was run" >&2
        exit 2
    fi
elif [ -n "$GENERATED" ]; then
    die "cannot read the Jobs in namespace $NAMESPACE; nothing was created"
else
    echo "::warning::cannot read the Jobs in namespace $NAMESPACE: whether an ingest is running is unknown" >&2
fi

if [ -n "$GENERATED" ]; then
    _cronjob=$($KC -n "$NAMESPACE" get cronjob "$APP" --ignore-not-found --request-timeout=30s -o name 2>/dev/null) ||
        die "cannot read cronjob/$APP in namespace $NAMESPACE; nothing was created"
    [ -n "$_cronjob" ] ||
        die "no cronjob/$APP in namespace $NAMESPACE: no question is stored (deploy with SITE_EVAL_ENABLED=true, or use --questions); nothing was created"
    if printf '%s\n' "$_jobs" | unfinished -e "^$APP-"; then
        die "an evaluation Job in namespace $NAMESPACE has not finished; run the sweep after it ends (sh scripts/airgap/site_eval.sh status shows it); nothing was created"
    fi
    _job="$APP-ranksweep-$(date -u +%Y%m%d%H%M%S)"
    _dir=$(mktemp -d)
    trap 'rm -rf "$_dir"' 0
    trap 'exit 130' INT
    trap 'exit 143' TERM
    $KC -n "$NAMESPACE" create job "--from=cronjob/$APP" "$_job" --dry-run=client -o json > "$_dir/job.json" 2>/dev/null ||
        die "cannot read a Job from cronjob/$APP in namespace $NAMESPACE; nothing was created"
    # The night's pod with the sweep's command: no second pod (a rerun resumes from the claim), a
    # deadline a little past the time limit, and no key for the reasoning model, which is not called.
    # shellcheck disable=SC2086 # OPTIONS holds words of digits, points and commas
    python3 -I -c '
import json, sys
path, minutes, options = sys.argv[1], int(sys.argv[2]), sys.argv[3:]
job = json.load(open(path))
spec = job["spec"]
spec["backoffLimit"] = 0
spec.pop("podFailurePolicy", None)
spec["activeDeadlineSeconds"] = minutes * 60 + 900
container, = [c for c in spec["template"]["spec"]["containers"] if c["name"] == "site-eval"]
container["command"] = ["python3", "-m", "rosetta.eval.rank_sweep"]
container["args"] = ["--root", "/lab", *options]
container["env"] = [e for e in container["env"] if e["name"] != "LLM_API_KEY"]
json.dump(job, open(path, "w"))
' "$_dir/job.json" "$MINUTES" $OPTIONS || die "cronjob/$APP is not this release's; nothing was created"
    $KC -n "$NAMESPACE" create -f "$_dir/job.json" --request-timeout=30s >/dev/null 2>&1 ||
        die "could not create job/$_job (the request was refused, or a Job of that name exists: rerun in a few seconds)"
    echo "$_job"
    next_step "$KC -n $NAMESPACE logs -f job/$_job (the summary; a sweep that stopped early resumes when this command is run again)"
    exit 0
fi

umask 077
[ -e "$STATE" ] || : > "$STATE"
chmod 600 "$STATE"
# A line cut by a lost connection stays a line of its own.
[ ! -s "$STATE" ] || printf '\n' >> "$STATE"
echo "==> Rank sweep in one agent pod (limit $MINUTES minutes); finished scores go to the state file" >&2
# The module reads all of stdin before it writes a line, so cat never meets its own output.
_rc=0
# shellcheck disable=SC2086 # OPTIONS holds words of digits, points and commas
{ cat -- "$STATE"; printf '\n{"rank_sweep": "questions"}\n'; cat -- "$QUESTIONS"; } |
    $KC -n "$NAMESPACE" exec -i deploy/rag-agent -c agent -- \
        python3 -m rosetta.eval.rank_sweep --stdin $OPTIONS >> "$STATE" || _rc=$?
exit "$_rc"
