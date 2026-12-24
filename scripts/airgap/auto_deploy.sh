#!/bin/sh
# AIR-GAP SIDE, off unless a site sets it up: deploys merged settings to one development namespace without a
# person (docs/deploy.md#automatic-deploy). A scheduler on the bastion runs it; it looks once and ends.
#
#   AUTO_DEPLOY_NAMESPACE=<namespace> AIRGAP_ENV=<settings checkout>/gap/config/<namespace>/airgap.env \
#       sh scripts/airgap/auto_deploy.sh
#
# Two marks, set in two places: AUTO_DEPLOY_NAMESPACE on the bastion, and the file auto-deploy beside the
# settings file, in git, with the lines
#   namespace=<the same namespace>
#   merging=<how merging into main is restricted, who checked it and when>
# apply.sh does the work. This decides only whether to call it: the newest commit of the merged main branch, for
# the release that a person's run of apply.sh proved here last, never while a change or an ingest runs, never when
# Qdrant or the index would change or the live Qdrant is not as recorded, and not again after one failure until a person's run of apply.sh ends with a proof.

stop_now() {
    echo "FAIL: $*" >&2
    exit 1
}
[ -n "${AUTO_DEPLOY_NAMESPACE:-}" ] ||
    stop_now "E_AUTO_OFF: automatic deploy is off: AUTO_DEPLOY_NAMESPACE is not set (docs/deploy.md#automatic-deploy)"
case "${AIRGAP_ENV:-}" in /*/airgap.env) ;; *) stop_now "E_AUTO_OFF: AIRGAP_ENV must be the full path of the airgap.env in the settings checkout" ;; esac
_folder=${AIRGAP_ENV%/*}
_git() { env -u GIT_DIR -u GIT_WORK_TREE -u GIT_INDEX_FILE -u GIT_COMMON_DIR git -c core.fsmonitor= -C "$_folder" "$@"; }
[ "$(_git symbolic-ref --short HEAD 2>/dev/null)" = main ] || stop_now "E_AUTO_BRANCH: $_folder is not in a checkout of branch main"
_git fetch --quiet origin main || stop_now "E_AUTO_FETCH: cannot fetch branch main of the settings project"
{ _git merge --quiet --ff-only FETCH_HEAD && [ "$(_git rev-parse HEAD)" = "$(_git rev-parse FETCH_HEAD)" ]; } >/dev/null 2>&1 ||
    stop_now "E_AUTO_BRANCH: the checkout is not the merged main branch (a local commit or change); a person must look at it"
_mark() { sed -n "s/^$1=//p" "$_folder/auto-deploy" 2>/dev/null | tr -d '\r' | head -n 1; }
[ "$(_mark namespace)" = "$AUTO_DEPLOY_NAMESPACE" ] ||
    stop_now "E_AUTO_OFF: $_folder/auto-deploy does not name namespace $AUTO_DEPLOY_NAMESPACE, so it is not deployed without a person"
[ -n "$(_mark merging | tr -d ' ')" ] ||
    stop_now "E_AUTO_MERGING: $_folder/auto-deploy does not say how merging into main is restricted (line merging=). Whoever can merge there changes the namespace"

. "$(dirname -- "$0")/common.sh"
. "$(dirname -- "$0")/image_identity.sh"
. "$(dirname -- "$0")/preflight.sh"
. "$(dirname -- "$0")/one_shot_job.sh"
. "$(dirname -- "$0")/compare.sh"

refuse_shell_settings
# Nothing but a merge may start a deploy here, so each file that a key names has to come from one too.
_unmerged=$(export_operator_env; python3 -I -B scripts/airgap/config_tool.py unmerged-files --env-file "$_AIRGAP_ENV_FILE") ||
    die "E_AUTO_FILES: the files that the settings name could not be checked. Nothing was changed"
[ -z "$_unmerged" ] ||
    die "E_AUTO_FILES: a file named by $_unmerged is not a committed, unchanged file of the settings folder (a link does not count), so it can change without a merge. Nothing was changed. Put it into $_folder, name it there (with its full path when the key takes a path) and merge that, or let a person run sh scripts/airgap/apply.sh"
resolve_deploy_inputs
[ "$NAMESPACE" = "$AUTO_DEPLOY_NAMESPACE" ] ||
    die "E_AUTO_OFF: the settings are for namespace $NAMESPACE, not for $AUTO_DEPLOY_NAMESPACE"
KC=${KC:-$(kc)}
settings_identity
[ -z "$SETTINGS_PROBLEM" ] || die "E_SETTINGS_UNCOMMITTED: $SETTINGS_PROBLEM. Nothing was changed"

# The sign of life that apply.sh and drift.sh print. $1 = the result.
record_look() {
    write_change_record "\"last-auto\":\"time=$(date -u +%Y-%m-%dT%H:%M:%SZ) result=$1 settings=$SETTINGS_ID\"" ||
        die "E_RECORD: cannot write ConfigMap $CHANGE_RECORD in namespace $NAMESPACE. Nothing was changed"
}
_record_time() { printf '%s\n' "$1" | sed -n 's/^time=\([^ ]*\) .*/\1/p' | tr -cd '0-9'; }

{ _try=$(read_change_record last-try) && _proof=$(read_change_record last-proof) && _auto=$(read_change_record last-auto); } ||
    die "cannot read ConfigMap $CHANGE_RECORD in namespace $NAMESPACE. Nothing was changed"
[ -n "$_proof" ] || die "E_AUTO_FIRST: no run of apply.sh by a person has ended with a proof here yet. Nothing was changed"
[ "$_try" = "$_proof" ] ||
    die "E_AUTO_STOPPED: the last run did not end with a proof ($_try). Nothing was changed, and nothing is tried again until a person's run of sh scripts/airgap/apply.sh ends with a proof"
case "$_auto" in *" result=stopped "*)
    [ "$(_record_time "$_proof")" -gt "$(_record_time "$_auto")" ] ||
        die "E_AUTO_STOPPED: an automatic deploy was refused ($_auto). Nothing was changed, and nothing is tried again until a person's run of sh scripts/airgap/apply.sh ends with a proof" ;;
esac
case "$_proof " in *" release=$IMAGE_SHA settings=$SETTINGS_ID "*)
    record_look nothing-new
    echo "Nothing new: settings $SETTINGS_ID are deployed and proved"
    exit 0 ;;
esac
_lock=$($KC -n "$NAMESPACE" get configmap rosetta-change-lock --ignore-not-found -o name 2>/dev/null) || die "cannot read the change lock. Nothing was changed"
read_job ingest || die "cannot read job/ingest. Nothing was changed"
if [ -n "$_lock" ] || ! job_ended; then
    record_look waiting
    echo "Waiting: another change or an ingest is running in namespace $NAMESPACE. Nothing was changed"
    exit 0
fi
# What this script read from the settings file must not reach apply.sh as if the shell had set it.
_read_here=$(python3 -I -B scripts/airgap/config_tool.py settings-among "$_OPERATOR_ENV_KEYS") || exit 1
# shellcheck disable=SC2086
if (unset $_read_here; exec sh scripts/airgap/apply.sh --confirm "$SETTINGS_ID" --unattended); then
    record_look deployed
else
    record_look stopped
    die "E_AUTO_STOPPED: settings $SETTINGS_ID were not deployed and proved; the cause is above. The last good settings: $_proof. Nothing is tried again until a person's run of sh scripts/airgap/apply.sh ends with a proof"
fi
