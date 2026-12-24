#!/bin/sh
# AIR-GAP SIDE, read-only: does the namespace still have what the settings say (docs/deploy.md#drift-check)?
#
#   sh scripts/airgap/drift.sh
#
# Exit 0: no difference. Exit 1: something differs, each named above the last line. Exit 2: not compared, or not
# all of it; that is never "no drift". It repairs nothing, asks no model and logs on to no live source (z/OS,
# Splunk, GitLab). It writes only to dist/drift/ in this checkout, so a scheduler may run it.

DRIFT_AT="the inputs"
DRIFT_RESULT=2
trap '[ "$DRIFT_RESULT" -ne 2 ] || echo "NOT COMPARED: stopped at $DRIFT_AT" >&2; exit "$DRIFT_RESULT"' EXIT
trap 'exit 2' INT TERM HUP

. "$(dirname -- "$0")/common.sh"
. "$(dirname -- "$0")/image_identity.sh"
. "$(dirname -- "$0")/preflight.sh"
. "$(dirname -- "$0")/compare.sh"

[ $# -eq 0 ] || die "usage: $0"
refuse_retired_keys
[ "${AIRGAP_DRYRUN:-0}" != "1" ] || die "AIRGAP_DRYRUN=1 reads no cluster, so nothing can be compared"
[ -z "${ARGOCD_PROJECT:-}" ] || die "ARGOCD_PROJECT is set: Argo CD keeps the record there and shows its own differences"
refuse_shell_settings
resolve_deploy_inputs
refuse_nfs_storage
resolve_qdrant_release_inputs
KC=${KC:-$(kc)}

DRIFT_AT="the last proof"
_proof=$(read_change_record last-proof) || die "cannot read ConfigMap $CHANGE_RECORD in namespace $NAMESPACE"
_try=$(read_change_record last-try) || die "cannot read ConfigMap $CHANGE_RECORD in namespace $NAMESPACE"
if [ -n "$_proof" ]; then
    _then=$(date -u -d "$(printf '%s\n' "$_proof" | sed -n 's/^time=\([^ ]*\) .*/\1/p')" +%s) || die "the time in ConfigMap $CHANGE_RECORD cannot be read"
    echo "==> Last proof: $((($(date +%s) - _then) / 86400)) days ago ($_proof)"
else
    echo "==> Last proof: none recorded by sh scripts/airgap/apply.sh"
fi
_auto=$(read_change_record last-auto) || die "cannot read ConfigMap $CHANGE_RECORD in namespace $NAMESPACE"
[ -z "$_auto" ] || echo "==> Automatic deploy, last sign of life: $_auto"
[ "$_try" = "$_proof" ] || echo "==> The last run of apply.sh did not end with a proof: $_try"

DRIFT_AT="a running change"
_lock=$($KC -n "$NAMESPACE" get configmap rosetta-change-lock --ignore-not-found -o 'jsonpath={.data.command} since {.data.since}' 2>/dev/null) ||
    die "cannot read the change lock in namespace $NAMESPACE"
[ -z "$_lock" ] || die "a change is running in namespace $NAMESPACE, so a comparison would show its middle: $_lock"

settings_identity
if [ -n "$SETTINGS_PROBLEM" ]; then echo "==> Settings: $SETTINGS_PROBLEM"
else echo "==> Settings revision $SETTINGS_ID, release $IMAGE_SHA"; fi
# What the site wrote, not a check: no script can see how GitLab restricts merging.
_merging=$(sed -n 's/^merging=//p' "${_AIRGAP_ENV_FILE%/*}/auto-deploy" 2>/dev/null | tr -d '\r' | head -n 1)
[ -z "$_merging" ] || echo "==> Marked for automatic deploy. Merging into main, as the site wrote it: $_merging"

FOUND=0
DRIFT_AT="the images, the charts or Helm's record"
compare_prepare dist/drift
DRIFT_AT="the live objects"
echo "==> Changed by hand: the cluster against the last deploy (! differs; an addition is not seen, prove.sh finds it for the agent)"
compare_live
[ "$CMP_FOUND" = 0 ] || FOUND=1
DRIFT_AT="the settings"
echo "==> Not deployed: the last deploy against these settings (+ added, - removed, ~ changed)"
compare_changes
[ "$CMP_FOUND" = 0 ] || FOUND=1
DRIFT_AT="the index"
echo "==> Index: the live generation against this release"
check_stored_layout
[ "$STORED_RULES_CHANGED" = 0 ] || FOUND=1

if [ "$FOUND" = 0 ]; then
    DRIFT_RESULT=0
    echo "NO DRIFT namespace=$NAMESPACE release=$IMAGE_SHA"
else
    DRIFT_RESULT=1
    echo "DRIFT namespace=$NAMESPACE release=$IMAGE_SHA: see the lines above. Nothing was repaired. To bring the namespace to its settings: sh scripts/airgap/apply.sh"
fi
