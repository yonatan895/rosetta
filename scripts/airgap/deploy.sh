#!/bin/sh
# AIR-GAP SIDE: deploy Qdrant (vendored chart, PROD sizing) and the
# agent (first-party Helm chart) into $NAMESPACE, then wait for Ready.
#
#   sh scripts/tools/run-task.sh airgap:deploy
#
# Prod Qdrant: 3 replicas / 500Gi RWO block / unprivileged / ClusterIP, no
# Route (charts/qdrant-openshift.values.yaml is never shrunk). No NFS. No Cloud.

. "$(dirname -- "$0")/common.sh"
. "$(dirname -- "$0")/image_identity.sh"
. "$(dirname -- "$0")/preflight.sh"
. "$(dirname -- "$0")/one_shot_job.sh"
. "$(dirname -- "$0")/change_lock.sh"

resolve_deploy_inputs

# Optional components: the resolve_* calls above select them; map_values.py
# refuses invalid selections before any mutation.
echo "==> NetworkPolicy $(describe_network_policy)"
echo "==> Qdrant NetworkPolicy $(describe_qdrant_policy)"
echo "==> Feedback service $(describe_feedback)"
if [ "$OPENWEBUI_ENABLED" = "true" ]; then
    require_openwebui_pin
fi
echo "==> Open WebUI front end $(describe_openwebui)"
echo "==> Splunk gateway $(describe_splunk_gateway)"
echo "==> GitLab gateway $(describe_gitlab_gateway)"
# Both team gateways on, with Team models: each tool set has its own Team model id (the chart's two connection
# entries). Deploy does not see Open WebUI's model rows, so the admin step is named every time.
# Which gateways this release runs is select_release_images' answer, here as at each wait.
select_release_images
if [ -n "${TEAM_MODEL_EGRESS_CIDRS:-}" ] && release_runs splunk_gateway && release_runs gitlab_gateway; then
    echo "==> Notice: both team gateways are on, so each tool set has its own Team model: team-splunk.<LLM_MODEL_REASONING> and team-gitlab.<LLM_MODEL_REASONING>. An admin edits each once, with its one tool server and Builtin Tools off (docs/deploy.md#team-models-both-gateways); deploy does not see model rows, so this line prints every time"
fi
echo "==> z/OS reads $(describe_zos_read)"

refuse_nfs_storage
resolve_qdrant_release_inputs
QDRANT_URL="http://${QDRANT_RELEASE}:6333"

# Registry image identity before any cluster change, on every entry path, for every image
# the chart renders (select_release_images, above); RUNNING_IMAGES is checked after rollout.
# shellcheck disable=SC2086
verify_registry_images $DEPLOY_IMAGES

KC=${KC:-$(kc)}
# The read-only preflight shared with airgap:validate (preflight.sh); dist keeps
# the release values, the render and the inventories the steps below use.
preflight_cluster_inputs dist
preflight_render dist
# Printed only here: map_values.py (preflight_render) has accepted the tool selection, so a
# value it refuses is shown nowhere.
[ "$TOOL_RESEARCH_ENABLED" != "true" ] || echo "==> Tool research $(describe_tool_research)"
describe_tunables "==> "
rm -f dist/openobserve-rendered.yaml dist/servicemonitor-rendered.yaml
if [ "$OTEL_BUNDLED" = "1" ]; then
    cat dist/app-helm-render/rosetta/templates/openobserve-*.yaml > dist/openobserve-rendered.yaml
    echo "==> OpenObserve keeps traces and metrics for $(sed -n '/ZO_COMPACT_DATA_RETENTION_DAYS/{n;s/[^0-9]//gp;}' dist/openobserve-rendered.yaml) days (OPENOBSERVE_RETENTION_DAYS); older data is deleted"
fi
if [ "$SERVICEMONITOR_DEPLOY" = "1" ]; then
    cp dist/app-helm-render/rosetta/templates/servicemonitor.yaml dist/servicemonitor-rendered.yaml
fi
preflight_cluster_state dist
refuse_rules_change dist

echo "==> Namespace: $NAMESPACE"
if [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
    if ! $KC get namespace "$NAMESPACE" >/dev/null 2>&1; then
        if command -v oc >/dev/null 2>&1; then
            oc new-project "$NAMESPACE"
        else
            $KC create namespace "$NAMESPACE"
        fi
    fi
fi

take_change_lock airgap:deploy
# Read again under the lock: an ingest or an alias switch may have ended since the preflight.
check_stored_layout > /dev/null
refuse_rules_change dist

# Retire the owned console Route (ADR-0018) first: a failed rollout must not keep a
# known path to the agent.
if [ "${OWNED_ROUTE_PRESENT:-0}" = "1" ]; then
    echo "==> Removing the retired owned Route rag-agent before the release"
    $KC -n "$NAMESPACE" delete route.route.openshift.io/rag-agent --ignore-not-found ||
        die "cannot remove the retired owned Route rag-agent before the release"
fi
if [ "${OPENWEBUI_ROUTE_INCOMPATIBLE:-0}" = "1" ]; then
    echo "==> Removing incompatible owned Route rag-openwebui before the release"
    $KC -n "$NAMESPACE" delete route.route.openshift.io/rag-openwebui --ignore-not-found ||
        die "cannot remove incompatible owned Route rag-openwebui before the release"
fi

keep_stopped_logons
[ -n "${ARGOCD_PROJECT:-}" ] || echo "==> Helm: Qdrant from the vendored chart with PROD values"
# "$@" is the chart overrides (with_qdrant_overrides, preflight.sh). Whatever the values
# files and flags produced, the Qdrant render must be private and hardened
# (check_qdrant_render.py) before any apply.
deploy_qdrant_release() {
    render_qdrant_release dist "$@"
    [ -n "${ARGOCD_PROJECT:-}" ] || run helm upgrade -i "$QDRANT_RELEASE" "$CHART" "$@"
}
with_qdrant_overrides release deploy_qdrant_release

# Both releases as one Application, and one sync that ends before the waits below (ADR-0016). It takes
# the inputs of the two Helm commands; the charts are the artifact whose registry digest was verified.
argocd_sync() {
    _as_charts=${IMAGE_DIGEST_CHARTS:-digest-verified-by-a-real-deploy}
    export INTERNAL_REGISTRY NAMESPACE QDRANT_RELEASE
    with_qdrant_overrides release python3 -I scripts/airgap/argocd_application.py build \
        dist/rosetta-release-values.yaml "$_as_charts" "$IMAGE_SHA-$(date -u +%s)" > dist/argocd-application.json ||
        die "cannot write the Argo CD Application"
    run $KC apply -f dist/argocd-application.json
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _as_wait=$(at_least_rollout_wait 600)
    _as_end=$(($(date +%s) + _as_wait))
    while :; do
        _as_rc=0
        _as_said=$(argocd_live | python3 -I scripts/airgap/argocd_application.py synced dist/argocd-application.json) || _as_rc=$?
        [ "$_as_rc" != 0 ] || break
        [ "$_as_rc" = 3 ] || die "E_ARGOCD_SYNC: Argo CD did not apply this release: $_as_said"
        [ "$(date +%s)" -lt "$_as_end" ] ||
            die "E_ARGOCD_TIMEOUT: Argo CD did not finish applying this release within ${_as_wait}s: $_as_said"
        sleep 3
    done
    echo "==> Argo CD applied both charts at $_as_charts"
}

if [ -n "${ARGOCD_PROJECT:-}" ]; then
    echo "==> Argo CD: Application rosetta, project $ARGOCD_PROJECT"
    argocd_sync
else
    echo "==> Helm: mainframe-rag application release"
    run helm upgrade --install mainframe-rag charts/rosetta \
        --namespace "$NAMESPACE" -f dist/rosetta-release-values.yaml --take-ownership --server-side=false
fi
[ "$OPENWEBUI_ENABLED" != "true" ] || verify_openwebui_route "${ROUTE_DESTINATION_CA_FILE:-}"
[ "${METRICS_ENABLED:-false}" = "true" ] || echo "==> Metrics off: ServiceMonitor not deployed"
[ "$OTEL_BUNDLED" = "1" ] || echo "==> OpenObserve not deployed (tracing off or external OTLP endpoint)"

# The agent pods that are being deleted, one "<seconds they may take> <name>" line each: nothing when
# there are none or the list cannot be read. A pod has that field only while it is being deleted.
leaving_agent_pods() {
    $KC -n "$NAMESPACE" get pods -l app=rag-agent --request-timeout=30s -o \
        'jsonpath={range .items[*]}{.metadata.deletionGracePeriodSeconds}{" "}{.metadata.name}{"\n"}{end}' \
        2>/dev/null | grep '^[0-9]' || true
}

# After a wait for the agent rollout ran out: whether the rollout only waits for old pods to finish their
# answers. Where a namespace quota holds no further pod, each new pod starts when an old one is gone.
# At most once per replica; a rollout that stands still for another reason is refused as before.
AGENT_UPDATED_SEEN=1
AGENT_ROLLOUT_WAITS=0
agent_rollout_goes_on() {
    _ag_now=$($KC -n "$NAMESPACE" get deployment/rag-agent --request-timeout=30s \
        -o 'jsonpath={.spec.replicas} {.status.updatedReplicas}' 2>/dev/null) || return 1
    case "$_ag_now" in ""|*[!0123456789\ ]*|" "*|*" ") return 1 ;; esac
    AGENT_ROLLOUT_WAITS=$((AGENT_ROLLOUT_WAITS + 1))
    [ "$AGENT_ROLLOUT_WAITS" -le "${_ag_now% *}" ] || return 1
    _ag_old=$(leaving_agent_pods)
    [ "${_ag_now#* }" -gt "$AGENT_UPDATED_SEEN" ] || [ -n "$_ag_old" ] || return 1
    AGENT_UPDATED_SEEN=${_ag_now#* }
    [ -z "$_ag_old" ] || echo "==> The agent rollout goes on: old pods finish the answers they are writing before new ones start (docs/deploy.md#agent-shutdown)"
}

# The old agent pods finish the answers they are writing. The deploy ends after them: the smoke test,
# prove and every exec on deploy/rag-agent could otherwise meet a pod of the release before.
wait_old_agent_pods() {
    _oa_end=""
    while _oa_pods=$(leaving_agent_pods); [ -n "$_oa_pods" ]; do
        if [ -z "$_oa_end" ]; then
            _oa_most=$(printf '%s\n' "$_oa_pods" | sort -n | sed -n '$s/ .*//p')
            _oa_end=$(($(date +%s) + _oa_most + 30))
            echo "==> Waiting for $(printf '%s\n' "$_oa_pods" | grep -c .) old agent pod(s), at most ${_oa_most}s: they finish the answers they are writing (docs/deploy.md#agent-shutdown)"
        fi
        if [ "$(date +%s)" -ge "$_oa_end" ]; then
            echo "WARNING: old agent pods are still being deleted: $(printf '%s\n' "$_oa_pods" | sed 's/^[0-9]* //' | tr '\n' ' '). The new release is ready; airgap:prove refuses until they are gone" >&2
            break
        fi
        sleep 3
    done
    unset _oa_end _oa_pods _oa_most
}

wait_rollout() {
    target=$1
    timeout_s=$(at_least_rollout_wait "$2")
    until $KC -n "$NAMESPACE" rollout status "$target" --timeout="${timeout_s}s"; do
        [ "$target" != "deploy/rag-agent" ] || ! agent_rollout_goes_on || continue
        echo "::error::Rollout failed for $target" >&2
        echo "==> Diagnostic: Pod statuses in $NAMESPACE" >&2
        $KC -n "$NAMESPACE" get pods -o wide 2>/dev/null || true
        echo "==> Diagnostic: Recent warning events" >&2
        $KC -n "$NAMESPACE" get events --field-selector type=Warning --sort-by=.lastTimestamp 2>/dev/null | tail -20 || true
        echo "==> Diagnostic: Pod logs (tail 50)" >&2
        $KC -n "$NAMESPACE" logs "$target" --tail=50 --all-containers=true 2>/dev/null || true
        die "rollout of $target did not succeed within ${timeout_s}s"
    done
}

if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    echo "[dryrun] workloads would be checked for readiness"
    echo "[dryrun] chart values kept at dist/rosetta-release-values.yaml"
    echo "[dryrun] rendered manifest kept at dist/agent-rendered.yaml"
    [ "$OTEL_BUNDLED" != "1" ] || echo "[dryrun] the OpenObserve dashboard would be loaded from the agent pod"
else
    wait_rollout "statefulset/$QDRANT_RELEASE" 600
    wait_rollout "deploy/rag-agent" 300
    wait_old_agent_pods
    # Asked again from the new pod when the preflight could not settle it (a first install, or
    # another endpoint). A window that is too large then fails a release that is already deployed.
    [ "$SERVED_WINDOW" = verified ] || check_served_window
    if [ "$OTEL_BUNDLED" = "1" ]; then
        wait_rollout "deploy/openobserve" 120
        [ "$OTEL_COLLECTOR" != "1" ] || wait_rollout "deploy/otelcol" 120
    fi
    if [ "$FEEDBACK_ENABLED" = "true" ]; then
        wait_rollout "statefulset/rag-feedback" 120
    fi
    # Open WebUI migrates its schema at startup (startupProbe allows 10 min), after the old pod has
    # finished the answers it is writing (docs/deploy.md#openwebui-shutdown).
    if [ "$OPENWEBUI_ENABLED" = "true" ]; then
        _ow_grace=$($KC -n "$NAMESPACE" get deployment/rag-openwebui --request-timeout=30s \
            -o 'jsonpath={.spec.template.spec.terminationGracePeriodSeconds}' 2>/dev/null) || _ow_grace=""
        case "$_ow_grace" in ""|*[!0123456789]*) _ow_grace=30 ;; esac
        # A pod that is ending names the time it was given; none when the old pod has already ended.
        _ow_ending=$($KC -n "$NAMESPACE" get pods -l app=rag-openwebui --request-timeout=30s \
            -o 'jsonpath={range .items[*]}{.metadata.deletionGracePeriodSeconds}{"\n"}{end}' 2>/dev/null \
            | sort -n | tail -n 1) || _ow_ending=""
        case "$_ow_ending" in
            ""|*[!0123456789]*) ;;
            *) echo "==> Open WebUI: waiting for the old pod to end, at most $_ow_ending s: it may be finishing answers. Nobody can log in until the new pod is ready." ;;
        esac
        wait_rollout "deploy/rag-openwebui" $((660 + _ow_grace))
    fi
    # Tags can move after the registry read-back: the running pods must report
    # the verified digests (fail closed; legacy cleanup below is skipped).
    # shellcheck disable=SC2086
    verify_running_images $RUNNING_IMAGES
    # Reconcile disabled legacy resources only after the selected workloads
    # are ready. PVCs are never members of this validated cleanup inventory.
    if [ -s dist/app-disabled-cleanup.json ]; then
        $KC -n "$NAMESPACE" delete -f dist/app-disabled-cleanup.json --ignore-not-found
    fi
    retire_console_serving_secret
    if [ "$OTEL_BUNDLED" = "1" ]; then
        if DASHBOARD_LINE=$(load_dashboard); then
            echo "==> $DASHBOARD_LINE"
        else
            echo "WARNING: the OpenObserve dashboard was not loaded: $DASHBOARD_LINE. The release is deployed and does not need it. To load it: sh scripts/airgap/dashboard.sh" >&2
        fi
    fi
    if [ "${RETIRED_COOKIE_IN_USE:-0}" = "1" ]; then
        echo "==> Notice: Secret rag-agent-oauth-cookie belonged to the retired console Route and this release no longer mounts it. A rollback to the previous bundle still needs it: once this release is accepted, delete it with '$KC -n $NAMESPACE delete secret rag-agent-oauth-cookie'. The next airgap:validate or airgap:deploy refuses while it exists."
    fi
fi
[ "$OPENWEBUI_ENABLED" != "true" ] || provision_openwebui_pipe
[ "$OPENWEBUI_ENABLED" != "true" ] || provision_openwebui_prompts
# The Splunk gateway is waited for after the docs platform: it serves only once its start-up backend check
# passes (startup probe 300 s) and may restart on a first enable until the site config is right.
if release_runs splunk_gateway && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
    _wait=$(at_least_rollout_wait 330)
    if ! $KC -n "$NAMESPACE" rollout status deploy/rag-splunk-gateway --timeout="${_wait}s"; then
        echo "==> Diagnostic: Splunk gateway start-up (the splunk_gateway_start line names the reason)" >&2
        $KC -n "$NAMESPACE" logs deploy/rag-splunk-gateway --tail=20 2>/dev/null || true
        die "Splunk gateway rag-splunk-gateway is not Ready within ${_wait}s; the rest of the release, the docs front end included, is deployed. Fix the gateway configuration (docs/deploy.md#splunk-gateway-deploy, steps 7-8) and re-run airgap:deploy, or set SPLUNK_GATEWAY_ENABLED=false"
    fi
    verify_running_images splunk_gateway
fi
# The GitLab gateway likewise: it serves only once its start-up token scope check passes.
if release_runs gitlab_gateway && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
    _wait=$(at_least_rollout_wait 330)
    if ! $KC -n "$NAMESPACE" rollout status deploy/rag-gitlab-gateway --timeout="${_wait}s"; then
        echo "==> Diagnostic: GitLab gateway start-up (the gitlab_gateway_start line names the reason)" >&2
        $KC -n "$NAMESPACE" logs deploy/rag-gitlab-gateway --tail=20 2>/dev/null || true
        die "GitLab gateway rag-gitlab-gateway is not Ready within ${_wait}s; the rest of the release, the docs front end included, is deployed. Fix the gateway configuration (docs/deploy.md#gitlab-gateway-deploy, steps 7-8) and re-run airgap:deploy, or set GITLAB_GATEWAY_ENABLED=false"
    fi
    verify_running_images gitlab_gateway
fi
# The z/OS bridge connects per call, never at start: not Ready is a pod or config
# fault (a refused setting exits 2 with a fixed line).
if [ -n "${AIRGAP_SYSTEMS:-}" ] && [ "$ZOS_READ_ENABLED" = "true" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
    # Every connector is asked before a failure is told, so that one does not hide another.
    _wait=$(at_least_rollout_wait 180)
    _not_ready=""
    while read -r _zc_name _zc_user _zc_token; do
        $KC -n "$NAMESPACE" rollout status "deploy/$_zc_name" --timeout="${_wait}s" </dev/null && continue
        _not_ready="$_not_ready $_zc_name"
        echo "==> Diagnostic: $_zc_name start-up (the 'mcp bridge:' line names the setting)" >&2
        $KC -n "$NAMESPACE" logs "deploy/$_zc_name" --tail=20 2>/dev/null </dev/null || true
    done <<EOF
$(zos_connectors)
EOF
    [ -z "$_not_ready" ] ||
        die "z/OS connectors not Ready within ${_wait}s:$_not_ready; the rest of the release is deployed, and the other systems can be read. Correct the entry in $ZOS_SYSTEMS_FILE (docs/deploy.md#systems-file) and re-run airgap:deploy, or write enabled: false under it"
    # shellcheck disable=SC2046
    verify_running_images $(zos_bridge_roles)
fi
if release_runs zos_bridge && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
    _wait=$(at_least_rollout_wait 180)
    if ! $KC -n "$NAMESPACE" rollout status deploy/rag-mcp-ftp --timeout="${_wait}s"; then
        echo "==> Diagnostic: z/OS bridge start-up (the 'mcp bridge:' line names the setting)" >&2
        $KC -n "$NAMESPACE" logs deploy/rag-mcp-ftp --tail=20 2>/dev/null || true
        die "z/OS bridge rag-mcp-ftp is not Ready within ${_wait}s; the rest of the release is deployed. Fix the bridge configuration (docs/deploy.md#zos-read-deploy) and re-run airgap:deploy, or set ZOS_READ_ENABLED=false"
    fi
    verify_running_images zos_bridge
fi
# Last step: only a completed rollout records a declared gap promotion.
record_gap_promotion

next_step "corpus ready? sh scripts/tools/run-task.sh airgap:ingest CORPUS_PVC=<pvc>   |   smoke: sh scripts/tools/run-task.sh airgap:smoke"
