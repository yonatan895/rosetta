#!/bin/sh
# AIR-GAP SIDE: bring a namespace to its settings, with one command by a person (docs/deploy.md#one-command).
#
#   sh scripts/airgap/apply.sh --show              validate and show what would change; nothing is changed
#   sh scripts/airgap/apply.sh                     the same, then ask, deploy, prove and record
#   sh scripts/airgap/apply.sh --confirm REVISION  the same without the question, for exactly the settings
#                                                  revision that --show named
#   --unattended (with --confirm): also stop when the release or anything of Qdrant would change, against
#                                  Helm's record or the live objects (auto_deploy.sh)
#
# It has no way of its own to deploy: validate.sh, deploy.sh and prove.sh do the work. One lock is held from the
# first check to the record (change_lock.sh). It does not load images and it never starts an ingest.

. "$(dirname -- "$0")/common.sh"
. "$(dirname -- "$0")/image_identity.sh"
. "$(dirname -- "$0")/preflight.sh"
. "$(dirname -- "$0")/one_shot_job.sh"
. "$(dirname -- "$0")/change_lock.sh"
. "$(dirname -- "$0")/compare.sh"

usage="usage: $0 [--show | --confirm <settings revision> [--unattended]]"
SHOW=0
CONFIRM=""
UNATTENDED=0
while [ $# -gt 0 ]; do
    case "$1" in
        --show) SHOW=1 ;;
        --unattended) UNATTENDED=1 ;;
        --confirm) [ -n "${2:-}" ] || die "$usage"; CONFIRM=$2; shift ;;
        *) die "$usage" ;;
    esac
    shift
done
[ "$SHOW" = 0 ] || [ -z "$CONFIRM" ] || die "$usage"
[ "$UNATTENDED" = 0 ] || [ -n "$CONFIRM" ] || die "$usage"
refuse_retired_keys
[ "${AIRGAP_DRYRUN:-0}" != "1" ] || die "AIRGAP_DRYRUN=1 reads no cluster, so there is nothing to compare with: use --show, which changes nothing"
[ -z "${ARGOCD_PROJECT:-}" ] ||
    die "E_APPLY_ARGOCD: ARGOCD_PROJECT is set, and there Argo CD keeps the record that this command compares with. Use sh scripts/tools/run-task.sh airgap:deploy, then sh scripts/airgap/prove.sh"
refuse_shell_settings

resolve_deploy_inputs
refuse_nfs_storage
resolve_qdrant_release_inputs
KC=${KC:-$(kc)}
settings_identity
[ -z "$SETTINGS_PROBLEM" ] || die "E_SETTINGS_UNCOMMITTED: $SETTINGS_PROBLEM. Nothing was changed. A deploy must be repeatable from what is committed"
[ -z "$CONFIRM" ] || [ "$CONFIRM" = "$SETTINGS_ID" ] ||
    die "E_CONFIRM: --confirm names another revision than the settings have now ($SETTINGS_ID). Nothing was changed. Look at the change with --show first"
_ns_error=$($KC get namespace "$NAMESPACE" 2>&1 >/dev/null) || case "$_ns_error" in
    *"(NotFound)"*) die "E_APPLY_FIRST: namespace $NAMESPACE does not exist. The first installation is sh scripts/tools/run-task.sh airgap:pipeline; this command is for every change after it" ;;
esac
unset _ns_error

echo "==> Settings revision $SETTINGS_ID, release $IMAGE_SHA, namespace $NAMESPACE"
_last=$(read_change_record last-try) || die "cannot read ConfigMap $CHANGE_RECORD in namespace $NAMESPACE. Nothing was changed"
case "$_last" in
    "") echo "==> No earlier run of this command is recorded here" ;;
    *" state=proved "*) echo "==> Last run: $_last" ;;
    *) echo "==> The last run did not end with a proof: $_last"
       echo "    Running again is safe: the comparison below is with what the cluster has now, and the deploy goes on from Helm's last complete revision" ;;
esac
unset _last

if [ "$SHOW" = 0 ]; then take_change_lock airgap:apply; fi
if [ "$UNATTENDED" = 1 ]; then
    # Read under the lock: a person may have deployed since auto_deploy.sh looked.
    { _last=$(read_change_record last-try) && _proof=$(read_change_record last-proof); } ||
        die "cannot read ConfigMap $CHANGE_RECORD in namespace $NAMESPACE. Nothing was changed"
    case "$_proof" in
        *" release=$IMAGE_SHA "*) ;;
        *) die "E_UNATTENDED_RELEASE: the last proof here is not for release $IMAGE_SHA (${_proof:-none}), and only a person changes the release. Nothing was changed. Run sh scripts/airgap/apply.sh" ;;
    esac
    [ "$_last" = "$_proof" ] ||
        die "E_UNATTENDED_UNPROVED: the last run here did not end with a proof ($_last). Nothing was changed. Run sh scripts/airgap/apply.sh"
    unset _last _proof
fi
sh scripts/airgap/validate.sh
check_stored_layout > /dev/null
mkdir -p dist
refuse_rules_change dist

echo ""
compare_prepare dist/apply
echo "==> 1. What this deploy changes (+ added, - removed, ~ changed; no Secret value is shown)"
compare_changes
if [ "$UNATTENDED" = 1 ]; then
    [ "$CP_INCOMPLETE" = 0 ] ||
        die "E_UNATTENDED_RECORD: Helm's last deploy here did not complete (see above). Nothing was changed. Run sh scripts/airgap/apply.sh"
    # Also a release that was deployed without apply.sh: the record's images are not this release's.
    if python3 scripts/airgap/change_view.py changes dist/apply/agent-recorded.yaml dist/apply/agent-rendered.yaml | grep -q '^ *~ .*\.image: '; then
        die "E_UNATTENDED_RELEASE: the namespace was last deployed with other images than release $IMAGE_SHA has, and only a person changes the release. Nothing was changed. Run sh scripts/airgap/apply.sh"
    fi
    compare_changes qdrant > /dev/null
    if [ "$CMP_FOUND" = 0 ]; then
        echo "==> The live Qdrant against the last deploy"
        compare_live qdrant
    fi
    [ "$CMP_FOUND" = 0 ] ||
        die "E_UNATTENDED_QDRANT: this deploy would touch Qdrant, by its settings or because the live Qdrant is not as the last deploy left it (see above), and only a person does that. Nothing was changed. Run sh scripts/airgap/apply.sh"
fi
echo "==> 2. What the cluster says to the new objects"
compare_accepted
echo "==> 3. What was changed by hand since the last deploy (this deploy may put it back)"
compare_live
echo "    The compared files are in dist/apply/"
[ "$SHOW" = 0 ] || {
    echo ""
    echo "Nothing was changed. To deploy exactly this: sh scripts/airgap/apply.sh --confirm $SETTINGS_ID"
    exit 0
}

if [ -z "$CONFIRM" ]; then
    [ -t 0 ] || die "E_APPLY_NOBODY: there is no terminal to ask on. Nothing was changed. Use --show, then --confirm $SETTINGS_ID"
    printf '\nDeploy this to namespace %s? Type the name of the namespace: ' "$NAMESPACE"
    read -r _answer || _answer=""
    [ "$_answer" = "$NAMESPACE" ] || die "not confirmed. Nothing was changed"
fi
_shown=$SETTINGS_ID
settings_identity
[ "$SETTINGS_ID" = "$_shown" ] || die "E_SETTINGS_MOVED: the settings changed while this command ran. Nothing was changed. Run it again"

# $1 = the state. A failed record stops the run only before the deploy ($2 = first).
record_run() {
    _rr_line="time=$(date -u +%Y-%m-%dT%H:%M:%SZ) state=$1 release=$IMAGE_SHA settings=$SETTINGS_ID"
    _rr_data="\"last-try\":\"$_rr_line\""
    [ "$1" != proved ] || _rr_data="$_rr_data,\"last-proof\":\"$_rr_line\""
    write_change_record "$_rr_data" && return 0
    [ "${2:-}" != first ] ||
        die "E_RECORD: cannot write ConfigMap $CHANGE_RECORD in namespace $NAMESPACE. Nothing was changed. This login needs get, create and patch on configmaps there"
    echo "WARNING: the result could not be recorded in ConfigMap $CHANGE_RECORD: $_rr_line" >&2
}

record_run deploying first
_rc=0
sh scripts/airgap/deploy.sh || _rc=$?
[ "$_rc" -eq 0 ] || {
    record_run deploy-failed
    die "E_APPLY_DEPLOY: the deploy did not complete; its own message is above. The namespace may be partly changed. Correct the cause and run this command again, or go back: take the last good settings (git revert) and run it again"
}
record_run proving
sh scripts/airgap/prove.sh || _rc=$?
[ "$_rc" -eq 0 ] || {
    record_run not-proved
    die "E_APPLY_PROVE: deployed, but not proved: the check that stopped it is named above. Correct the cause and run this command again, or go back: take the last good settings (git revert) and run it again"
}
record_run proved
echo "APPLIED AND PROVED release=$IMAGE_SHA settings=$SETTINGS_ID namespace=$NAMESPACE"
