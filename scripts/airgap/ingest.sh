#!/bin/sh
# One-shot ingest Job against the production stack:
#   sh scripts/tools/run-task.sh airgap:ingest CORPUS_PVC=<existing-pvc>
# Mounts the corpus PVC (any backing, e.g. read-only NFS) read-only at /corpus; never hash mode.
# A job/ingest that has not finished, or cannot be read, refuses the run before any change;
# --replace-running --confirm <uid> deletes the running Job with that uid and starts a new one.
# Exit 124: this launcher stopped waiting and the Job may still run (one_shot_job.sh).

. "$(dirname -- "$0")/common.sh"
. "$(dirname -- "$0")/image_identity.sh"
. "$(dirname -- "$0")/one_shot_job.sh"
. "$(dirname -- "$0")/change_lock.sh"

usage="usage: $0 [--replace-running --confirm <uid of the running job/ingest>]"
REPLACE_RUNNING=false
CONFIRM=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --replace-running) REPLACE_RUNNING=true; shift ;;
        --confirm)
            [ "$#" -ge 2 ] || die "$usage"
            CONFIRM=$2
            shift 2 ;;
        --help|-h) echo "$usage"; exit 0 ;;
        *) die "unknown argument: $1 ($usage)" ;;
    esac
done
case "$REPLACE_RUNNING:$CONFIRM" in
    true:|false:?*) die "--replace-running and --confirm <uid> go together ($usage)" ;;
esac

enforce_product_rules
resolve_aliases
require_env INTERNAL_REGISTRY NAMESPACE IMAGE_SHA CORPUS_PVC EMBED_MODEL DENSE_DIM EMBED_MODEL_REVISION EMBED_BASE_URL STORAGE_CLASS
require_embed_revision
check_secret_name "${GATEWAY_API_KEY_SECRET:-}" GATEWAY_API_KEY_SECRET
check_secret_name "${PULL_SECRET:-}" PULL_SECRET
check_secret_name "${GATEWAY_CA_CONFIGMAP:-}" GATEWAY_CA_CONFIGMAP
resolve_observability
case "$IMAGE_SHA" in
    ""|HEAD) die "IMAGE_SHA must be the packed git SHA (see dist/MANIFEST.txt)" ;;
esac
MANIFEST=$(find_manifest)
check_manifest_sha
check_checkout_sha
check_gap_release_stage "$MANIFEST"
require_kc
refuse_nfs_storage
KC=${KC:-$(kc)}

# "5 h 12 min ago" for an RFC 3339 time, nothing when this host cannot tell.
time_ago() {
    _then=$(date -u -d "$1" +%s 2>/dev/null) || return 0
    _age=$(($(date -u +%s) - _then))
    [ "$_age" -lt 0 ] || echo " ($((_age / 3600)) h $((_age % 3600 / 60)) min ago)"
    unset _then _age
}

# The refusal while job/ingest (JR_UID) has not finished. Its age and last log line are
# read for the text only: an empty answer changes nothing about the refusal.
refuse_running_ingest() {
    _created=$($KC -n "$NAMESPACE" get job ingest --request-timeout=30s \
        -o jsonpath='{.metadata.creationTimestamp}' 2>/dev/null) || _created=""
    _last=$($KC -n "$NAMESPACE" logs job/ingest --tail=1 --request-timeout=30s 2>/dev/null |
        tail -n 1 | LC_ALL=C tr -d '\000-\037\177' | LC_ALL=C cut -c1-400) || _last=""
    cat >&2 <<EOF
FAIL: job/ingest in namespace $NAMESPACE has not finished, so no new ingest was started. Nothing was changed; that Job goes on.
    Started: ${_created:-unknown}$([ -z "$_created" ] || time_ago "$_created")
    Its last log line: ${_last:-none (no pod has written one yet, or the log cannot be read)}
    Watch it: $KC -n $NAMESPACE logs -f job/ingest
    Its state: $KC -n $NAMESPACE get job ingest (run the ingest again once it is Complete or Failed)
    To stop that Job and start a new one instead: CORPUS_PVC=$CORPUS_PVC sh scripts/airgap/ingest.sh --replace-running --confirm $JR_UID
EOF
    exit 1
}

# One judgement, before anything changes: the delete below names the uid judged here, so a
# Job that another launcher creates after it is never deleted.
OLD_JOB_UID=""
if [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
    read_job ingest ||
        die "cannot read job/ingest in namespace $NAMESPACE, so whether an ingest is running is not known. Nothing was changed. Try: $KC -n $NAMESPACE get job ingest"
    if [ "$REPLACE_RUNNING" = true ]; then
        ! job_ended ||
            die "no job/ingest is running in namespace $NAMESPACE (it has ended, is being deleted, or does not exist), so there is nothing to replace. Nothing was changed. Look at how it ended before a new run without --replace-running"
        [ "$JR_UID" = "$CONFIRM" ] ||
            die "--confirm names another Job than the running job/ingest (uid $JR_UID). Nothing was changed"
    else
        job_ended || refuse_running_ingest
    fi
    OLD_JOB_UID=$JR_UID
fi
check_gateway_ca
# Before any cluster change; on the release path the Job then renders the image as repository@digest.
verify_registry_images ingest

QDRANT_URL="http://${QDRANT_RELEASE}:6333"
# Unset: as long as the Job itself may run (INGEST_JOB_DEADLINE_S, common.sh).
INGEST_TIMEOUT=${INGEST_TIMEOUT:-$INGEST_JOB_DEADLINE_S}
case "$INGEST_TIMEOUT" in
    0|*[!0-9]*) die "INGEST_TIMEOUT must be a whole number of seconds from 1 (unset: the Job's own deadline, $INGEST_JOB_DEADLINE_S)" ;;
esac
INGEST_WORK_SIZE=${INGEST_WORK_SIZE:-100Gi}   # CI-rehearsal knob; default = prod size
# Fails closed before rendering or any cluster mutation.
validate_collection_policy required
refuse_policy_without_peers
mkdir -p dist

# Maintenance flags go through this validated launcher, never ad-hoc applies. One Job
# name and the shared ingest-work PVC keep the host-local target lock meaningful (there
# is no distributed lock). Labels may carry '/', '|' and spaces: only shell/YAML
# breakers are rejected; the backend refuses revisions outside the approved inventory.
REINGEST=$(bool_flag INGEST_REINGEST false)
if [ -n "${INGEST_RETIRE_DOCS:-}" ]; then
    _old_ifs=$IFS
    _nl='
'
    IFS=",$_nl"
    set -f  # operator input is data, never a pathname pattern
    for _entry in $INGEST_RETIRE_DOCS; do
        _entry=$(printf '%s' "$_entry" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
        [ -n "$_entry" ] || continue
        case "$_entry" in
            @*|*@) die "malformed INGEST_RETIRE_DOCS entry '$_entry': expected DOCID or DOCID@SOURCEREV (empty side of '@')" ;;
            *'"'*|*\\*|*\**|*\?*) die "malformed INGEST_RETIRE_DOCS entry '$_entry': quotes, backslashes and wildcards are not allowed" ;;
        esac
        if printf '%s' "$_entry" | LC_ALL=C grep -q '[[:cntrl:]]'; then
            die "malformed INGEST_RETIRE_DOCS entry: control characters are not allowed"
        fi
    done
    set +f
    IFS=$_old_ifs
    unset _old_ifs _nl _entry
fi

echo "==> Helm: explicit ingest Job (corpus PVC: $CORPUS_PVC)"
# Opt out of deploy-owned parts: the Route, Open WebUI (its Route needs the service CA
# only deploy fetches), the Splunk and GitLab gateways (need Open WebUI), z/OS reads (live reads need it)
# and tool research (an answer-path mode; its dataset_read needs z/OS reads).
OPENWEBUI_ENABLED=false SPLUNK_GATEWAY_ENABLED=false GITLAB_GATEWAY_ENABLED=false ZOS_READ_ENABLED=false DECOMPILER_ENABLED=false SITE_TOOLS_ENABLED=false \
    TOOL_RESEARCH_ENABLED=false TOOL_RESEARCH_TOOLS= map_app_values --out dist/rosetta-ingest-values.yaml
helm template mainframe-rag charts/rosetta -f dist/rosetta-ingest-values.yaml \
    --namespace "$NAMESPACE" --show-only templates/ingest-job.yaml > dist/ingest-rendered.yaml
helm template mainframe-rag charts/rosetta -f dist/rosetta-ingest-values.yaml \
    --namespace "$NAMESPACE" --show-only templates/ingest-work-pvc.yaml > dist/ingest-work-rendered.yaml
fail_on_placeholders dist/ingest-rendered.yaml ingest
# CI-rehearsal knob (never set in the air gap): client-side strategic-merge patch of the
# rendered Job (e.g. lab-quota resources); the production template stays untouched.
INGEST_EXTRA_PATCH=${INGEST_EXTRA_PATCH:-}
if [ -n "$INGEST_EXTRA_PATCH" ]; then
    require_ci_rehearsal INGEST_EXTRA_PATCH "$INGEST_SIZING_KEYS"
    [ -f "$INGEST_EXTRA_PATCH" ] || die "INGEST_EXTRA_PATCH file not found: $INGEST_EXTRA_PATCH"
    $KC patch --local -f dist/ingest-rendered.yaml \
        -p "$(cat "$INGEST_EXTRA_PATCH")" -o yaml > dist/ingest-rendered-patched.yaml
    # Only container resources may differ; no hash-embedding env may appear.
    python3 scripts/airgap/check_ingest_patch.py dist/ingest-rendered.yaml dist/ingest-rendered-patched.yaml ||
        die "INGEST_EXTRA_PATCH may only change container resources (the patched Job differs elsewhere)"
    mv dist/ingest-rendered-patched.yaml dist/ingest-rendered.yaml
fi
check_ingest_qdrant_key dist/ingest-rendered.yaml ingest
require_gateway_secret_keys embed-api-key context-llm-api-key
require_secret_keys "${PULL_SECRET:-}" .dockerconfigjson

take_change_lock airgap:ingest
# The scratch PVC is deliberately outside the app release: create it only when absent.
if [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
    _scratch=$($KC -n "$NAMESPACE" get pvc ingest-work --ignore-not-found -o name) || die "cannot check ingest-work PVC"
    if [ -z "$_scratch" ]; then
        $KC apply -f dist/ingest-work-rendered.yaml
    fi
fi
# Jobs are immutable, so the earlier one goes first, and its pods with it (foreground): a
# terminating pod may hold the publisher lock.
if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    echo "[dryrun] refuse while job/ingest has not finished or cannot be read (--replace-running --confirm <uid> replaces a running one)"
    echo "[dryrun] remove a finished earlier job/ingest: $KC delete --raw $(job_api_path ingest), conditional on the uid judged finished, foreground; wait up to 300s until it is gone"
elif [ -n "$OLD_JOB_UID" ]; then
    if delete_job_by_uid ingest "$OLD_JOB_UID"; then
        $KC -n "$NAMESPACE" wait --for=delete job/ingest --timeout=300s --request-timeout=30s >/dev/null 2>&1 || true
    fi
    read_job ingest || die "cannot read job/ingest in namespace $NAMESPACE after the request to delete the earlier one; no new ingest was started"
    [ -z "$JR_UID" ] || [ "$JR_UID" = "$OLD_JOB_UID" ] ||
        die "another job/ingest was created in namespace $NAMESPACE after the check (another run of this command?); it was not deleted and no new ingest was started"
    [ -z "$JR_UID" ] ||
        die "the earlier job/ingest is not gone yet (its delete was refused, or its pod is still stopping); no new ingest was started. Run again once this shows nothing: $KC -n $NAMESPACE get job ingest --ignore-not-found"
fi
run $KC apply -f dist/ingest-rendered.yaml
# From here the unfinished Job itself keeps other changes out, also when this launcher stops.
release_change_lock
trap - EXIT INT TERM HUP PIPE
[ "$INGEST_TIMEOUT" -ge "$INGEST_JOB_DEADLINE_S" ] ||
    echo "==> INGEST_TIMEOUT=$INGEST_TIMEOUT is shorter than the Job's own deadline ($INGEST_JOB_DEADLINE_S s): the Job may run on after this launcher stops waiting. Take INGEST_TIMEOUT out of airgap.env to wait as long as the Job may run."

if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    echo "[dryrun] $KC -n $NAMESPACE wait --for=condition=complete job/ingest --timeout=${INGEST_TIMEOUT}s"
    echo "[dryrun] rendered manifest kept at dist/ingest-rendered.yaml"
else
    watch_one_shot_job ingest "$INGEST_TIMEOUT" airgap:ingest follow
fi

next_step "sh scripts/tools/run-task.sh airgap:smoke"
