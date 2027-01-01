#!/bin/sh
# Read-only release preflight of airgap:deploy, shared with airgap:validate so both
# refuse the same inputs with the same message. Sourced after common.sh by deploy.sh
# and validate.sh only, so it stays out of the signing closure. Functions write only
# under the work directory they are given (deploy: dist; validate: a temp directory).

# This release's extraction-rules version, by the package's own rule
# (src/rosetta/ingest/rules_version.py, standard library only) over this
# checkout's rule modules: the version its agent requires of the live generation.
# check_stored_layout (common.sh) calls it; it lives here, with the preflight that
# runs that check, because it loads the module by path, which the signing closure
# (tests/helpers_signing_closure.py) refuses in any file it reaches.
release_rules_version() {
    python3 -I -c 'import importlib.util as u, sys
s = u.spec_from_file_location("rules_version", sys.argv[1])
m = u.module_from_spec(s)
s.loader.exec_module(m)
print(m.extraction_rules_version())' src/rosetta/ingest/rules_version.py
}

require_qdrant_values_file() {
    [ -f charts/qdrant-openshift.values.yaml ] && [ -r charts/qdrant-openshift.values.yaml ] ||
        die "required Qdrant values file is missing or unreadable: charts/qdrant-openshift.values.yaml"
}

# map_values.py (preflight_render) checks the full 40-hex form with its own text.
require_image_sha() {
    case "$IMAGE_SHA" in
        ""|HEAD) die "IMAGE_SHA must be the packed git SHA (see dist/MANIFEST.txt)" ;;
    esac
}

# Exactly one vendored Qdrant chart: never pick one of several. Sets CHART.
select_qdrant_chart() {
    CHART=""
    _chart_count=0
    for _c in charts/qdrant-*.tgz; do
        [ -f "$_c" ] || continue
        CHART=$_c
        _chart_count=$((_chart_count + 1))
    done
    [ "$_chart_count" -eq 1 ] || die "exactly one vendored Qdrant chart is required (charts/qdrant-*.tgz); found $_chart_count"
    # A packed MANIFEST binds the chart bytes (skipped in dry-run, which mutates nothing).
    if [ -n "${MANIFEST:-}" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
        _chart_packed=$(release_fact fact "$MANIFEST" chart_sha256) || _chart_packed=""
        [ -n "$_chart_packed" ] || die "packed MANIFEST ($MANIFEST) has no chart_sha256 — cannot verify the vendored Qdrant chart"
        _chart_actual=$(sha256sum "$CHART" | awk '{print $1}')
        [ "$_chart_actual" = "$_chart_packed" ] || die "vendored Qdrant chart $CHART does not match the packed MANIFEST chart_sha256 — wrong or altered chart for this sneakernet bundle"
        echo "==> Qdrant chart $CHART verified against packed MANIFEST"
    else
        echo "==> Notice: Qdrant chart $CHART is not release-verified (dry-run or no packed MANIFEST)"
    fi
    unset _c _chart_count _chart_packed _chart_actual
}

# Defaults and validates the Qdrant release inputs before any cluster change.
resolve_qdrant_release_inputs() {
    SNAPSHOT_STORAGE_CLASS=${SNAPSHOT_STORAGE_CLASS:-$STORAGE_CLASS}
    # The chart appends "-unprivileged" to the tag (useUnprivilegedImage=true),
    # so strip it from the pin. Always derived (no key sets it; QDRANT_TAG is retired),
    # so it matches load.sh.
    QDRANT_IMAGE_TAG=$(echo "${QDRANT_IMAGE:-docker.io/qdrant/qdrant:v1.19.2-unprivileged}" | sed "s/.*://; s/-unprivileged\$//")
    validate_helm_inputs
    # CI-rehearsal knob (never set in the air gap); empty keeps the git values.
    QDRANT_EXTRA_VALUES=${QDRANT_EXTRA_VALUES:-}
    QDRANT_OPERATOR_SECRET_ENABLED=$(bool_flag QDRANT_OPERATOR_SECRET_ENABLED false)
}

# Every input of a deploy, resolved and checked before anything is rendered or read from the cluster.
resolve_deploy_inputs() {
    require_qdrant_values_file
    enforce_product_rules
    resolve_aliases
    require_env INTERNAL_REGISTRY NAMESPACE STORAGE_CLASS EMBED_MODEL DENSE_DIM EMBED_MODEL_REVISION EMBED_BASE_URL
    require_embed_revision
    check_secret_name "${GATEWAY_API_KEY_SECRET:-}" GATEWAY_API_KEY_SECRET
    check_secret_name "${PULL_SECRET:-}" PULL_SECRET
    check_secret_name "${GATEWAY_CA_CONFIGMAP:-}" GATEWAY_CA_CONFIGMAP
    resolve_observability
    resolve_network_policy
    resolve_feedback
    resolve_openwebui
    resolve_splunk_gateway
    resolve_gitlab_gateway
    resolve_zos_read
    refuse_unknown_zos_keys
    refuse_unknown_keys
    resolve_tool_research
    require_image_sha
    MANIFEST=$(find_manifest)
    check_manifest_sha
    check_checkout_sha
    check_gap_release_stage "$MANIFEST"
    select_qdrant_chart
    require_kc
    command -v helm >/dev/null 2>&1 || die "helm is required on the air-gap bastion"
}

# Helm refuses an upgrade while its latest record says "pending", which a killed deploy leaves behind for good.
refuse_pending_helm() {
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _hp_found=$($KC -n "$NAMESPACE" get secret \
        -l "owner=helm,name in (mainframe-rag,$QDRANT_RELEASE),status in (pending-install,pending-upgrade,pending-rollback)" \
        -o 'jsonpath={range .items[*]}{.metadata.name}{" "}{end}' 2>/dev/null) ||
        die "E_HELM_UNREADABLE: cannot read Helm's records (Secrets) in namespace $NAMESPACE. Nothing was changed."
    _hp_found=${_hp_found% }
    [ -z "$_hp_found" ] ||
        die "E_HELM_PENDING: Helm's record $_hp_found says that an earlier deploy never ended, and Helm refuses the next one until that is settled. Nothing was changed. If a deploy is running elsewhere, wait for it. If it was cut off (killed, lost connection), remove that record only, then deploy again: $KC -n $NAMESPACE delete secret $_hp_found. The deploy goes on from the last complete revision, or from the start when there is none; no workload and no data are touched by this"
    unset _hp_found
}

# Before any change, the one check for every way a z/OS connector pod can be replaced (deploy.sh and validate.sh are
# the only ones that lead to a new pod): no pod may start with a password that z/OS has refused. The count of refused logons
# lives in the pod, so a new pod does not know of it. Asked are the running pods, whatever settings made them, and what an
# earlier deploy kept of pods that are gone (keep_stopped_logons). A pod that does not answer is told of and refuses nothing.
# A site that has only ever used the single-system keys is told and not refused.
ZOS_LOGON_STOPS=rag-zos-logon-stops
STOPPED_LOGONS=""  # "SECRET SINCE KIND" of each password that is still refused
refuse_stopped_logons() {
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _sl_pods=$($KC -n "$NAMESPACE" get pods -l app=rag-mcp-ftp --request-timeout=30s -o json 2>/dev/null |
        python3 -I scripts/airgap/logon_stops.py pods) || {
        [ "${ZOS_READ_ENABLED:-false}" != "true" ] ||
            echo "==> Notice: the running z/OS connectors could not be listed, so whether z/OS refused a logon could not be checked"
        return 0
    }
    if _sl_kept=$($KC -n "$NAMESPACE" get configmap "$ZOS_LOGON_STOPS" --ignore-not-found --request-timeout=30s -o json 2>/dev/null) &&
        _sl_kept=$(printf '%s' "$_sl_kept" | python3 -I scripts/airgap/logon_stops.py kept); then :; else
        _sl_kept=""
        [ "${ZOS_READ_ENABLED:-false}" != "true" ] ||
            echo "==> Notice: ConfigMap $ZOS_LOGON_STOPS could not be read, so whether z/OS refused a logon of a connector that is gone could not be checked"
    fi
    _sl_good=" "
    while read -r _sl_pod _sl_secret _sl_started _sl_kind; do
        [ -n "$_sl_pod" ] || continue
        if [ "$_sl_pod" = - ]; then
            # A pod that runs with this Secret and has not stopped keeps a count of its own.
            case "$_sl_good" in *" $_sl_secret "*) continue ;; esac
        else
            _sl_open=$($KC -n "$NAMESPACE" exec "pod/$_sl_pod" -c bridge --request-timeout=30s -- python3 -I -c \
                'import json, urllib.request; print(json.load(urllib.request.urlopen("http://127.0.0.1:8081/healthz", timeout=5))["logon_breaker_open"])' \
                2>/dev/null </dev/null) || _sl_open=unknown
            case "$_sl_open" in
                False) _sl_good="$_sl_good$_sl_secret "
                       continue ;;
                True) ;;
                *) echo "==> Notice: connector pod $_sl_pod did not answer, so whether z/OS refused its logon could not be checked"
                   continue ;;
            esac
        fi
        _sl_rc=0
        # Nothing at all means that the Secret is gone, and its password with it.
        if _sl_written=$($KC -n "$NAMESPACE" get secret "$_sl_secret" --ignore-not-found --show-managed-fields --request-timeout=30s \
            -o 'jsonpath={.metadata.creationTimestamp} {.metadata.managedFields[*].time}' 2>/dev/null </dev/null); then
            [ -n "$_sl_written" ] || continue
            printf '%s' "$_sl_written" | python3 -I scripts/airgap/logon_stops.py unchanged "$_sl_started" || _sl_rc=$?
        else
            _sl_rc=2
        fi
        [ "$_sl_rc" != 1 ] || continue
        STOPPED_LOGONS="$STOPPED_LOGONS$_sl_secret $_sl_started $_sl_kind
"
        if [ "$_sl_rc" != 0 ]; then
            if [ "$_sl_pod" = - ]; then
                echo "==> Notice: z/OS refused a logon with Secret $_sl_secret before, and the Secret could not be read, so whether its password was corrected could not be checked"
            else
                echo "==> Notice: connector pod $_sl_pod stopped its z/OS logons, and Secret $_sl_secret could not be read, so whether its password was corrected could not be checked"
            fi
            continue
        fi
        while read -r _sl_name _sl_user _sl_token; do
            [ -n "$_sl_name" ] || continue
            [ "$_sl_user" = "$_sl_secret" ] || {
                secret_values_equal "$_sl_user" ftp-user "$_sl_secret" ftp-user </dev/null &&
                    secret_values_equal "$_sl_user" ftp-password "$_sl_secret" ftp-password </dev/null
            } || continue
            _refuse_stopped_logon
        done <<EOF
$(zos_password_holders)
EOF
    done <<EOF
$_sl_pods
$_sl_kept
EOF
    unset _sl_pods _sl_pod _sl_secret _sl_started _sl_kind _sl_open _sl_written _sl_good _sl_rc _sl_name _sl_user _sl_token
}

# "WORKLOAD USER_SECRET" of each pod that this release starts with a z/OS password.
zos_password_holders() {
    [ "${ZOS_READ_ENABLED:-false}" = "true" ] || return 0
    if [ -n "${AIRGAP_SYSTEMS:-}" ]; then zos_connectors; else echo "rag-mcp-ftp ${ZOS_READ_SECRET:-}"; fi
}

_refuse_stopped_logon() {
    _sl_who="the z/OS bridge (ZOS_READ_SECRET=$_sl_user)"
    _sl_else="set ZOS_READ_ENABLED=false and take its tools out of TOOL_RESEARCH_TOOLS to deploy the rest"
    if [ -n "${AIRGAP_SYSTEMS:-}" ]; then
        _sl_who="${_sl_name#rag-mcp-ftp-} of $ZOS_SYSTEMS_FILE"
        _sl_else="write enabled: false under that connector to deploy the others"
    elif [ "$_sl_kind" = single ]; then
        echo "==> Notice: z/OS refused the logons of the bridge, and Secret $_sl_secret was not changed since: a new bridge pod sends that password once more. Correct it first (docs/deploy.md#zos-logon-stop)"
        return 0
    fi
    [ "$_sl_pod" = - ] ||
        die "E_ZOS_LOGON_STOPPED: pod $_sl_pod stopped its z/OS logons, and Secret $_sl_secret was not changed since that pod started, so $_sl_who would send a password again that z/OS may have refused. Nothing was changed. Correct the password in the Secret (docs/deploy.md#zos-logon-stop), or $_sl_else"
    die "E_ZOS_LOGON_STOPPED: a connector that is gone had stopped its z/OS logons, and its Secret $_sl_secret was not changed since, so $_sl_who would send a password again that z/OS may have refused. Nothing was changed. Correct the password in the Secret (docs/deploy.md#zos-logon-stop), or $_sl_else. If the password is right and the user was corrected on z/OS instead, delete the record of it: $KC -n $NAMESPACE delete configmap $ZOS_LOGON_STOPS"
}

# Right before the release changes: what refuse_stopped_logons found is kept, because this deploy may remove the pod that
# knows it (reads off, enabled: false, an entry taken out). Secret names and times, never a value.
keep_stopped_logons() {
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    if [ -z "$STOPPED_LOGONS" ]; then
        [ -z "${_sl_kept:-}" ] || $KC -n "$NAMESPACE" delete configmap "$ZOS_LOGON_STOPS" --ignore-not-found >/dev/null || true
        return 0
    fi
    printf '%s' "$STOPPED_LOGONS" | python3 -I scripts/airgap/logon_stops.py keep "$ZOS_LOGON_STOPS" |
        $KC -n "$NAMESPACE" apply -f - >/dev/null ||
        echo "==> Notice: z/OS refused a logon, and that could not be kept in ConfigMap $ZOS_LOGON_STOPS: correct the password in Secret $(printf '%s' "$STOPPED_LOGONS" | sed 's/ .*//' | sort -u | tr '\n' ' ')before a connector uses it again"
}

# Cluster inputs read before the render; saves the namespace service CA (destination
# CA of the Open WebUI reencrypt Route) as $1/namespace-service-ca.crt.
preflight_cluster_inputs() {
    check_gateway_ca
    # Before the render: a missing key would otherwise fail later as CreateContainerConfigError.
    require_splunk_gateway_secrets
    require_gitlab_gateway_secrets
    require_zos_read_secrets
    refuse_stopped_logons
    require_tool_research_secrets
    require_group_statement_secret
    require_department_keys
    check_retired_console_cookie
    mkdir -p "$1"
    if [ "$OPENWEBUI_ENABLED" = "true" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
        ROUTE_DESTINATION_CA_FILE=$1/namespace-service-ca.crt
        fetch_route_destination_ca "$ROUTE_DESTINATION_CA_FILE"
    fi
}

# SITE_EVAL_ARMS against the registry and the serving values (site_eval_arms.py owns its
# refusals): before the release values, so validate and deploy refuse with the same text and
# nothing is rendered. Unset runs nothing.
check_site_eval_arms() {
    [ -n "${SITE_EVAL_ARMS:-}" ] || return 0
    command -v python3 >/dev/null 2>&1 || die "python3 is required for Helm release values"
    export_operator_env
    python3 -I -B scripts/airgap/site_eval_arms.py || exit 1
}

# Site tunables (scripts/airgap/tunables.py): the set keys as KEY=value and the measured
# ones away from their default, then the changed limits and the settings preset, each line after prefix $1. Prints
# nothing while none is set, so an unset key changes no script output; a refused value is printed nowhere.
describe_tunables() {
    export_operator_env
    python3 -I scripts/airgap/tunables.py --describe "$1" || exit 1
    # Each operator key that is set and changes nothing (docs/deploy.md#no-effect): said, never a reason to stop.
    python3 -I scripts/airgap/operator_keys.py --no-effect "$1Notice: " || true
    [ -z "${AIRGAP_LIMITS:-}" ] || python3 -I -B scripts/airgap/limits_file.py --describe "$1" || exit 1
    [ -z "${AIRGAP_SYSTEMS:-}" ] || python3 -I -B scripts/airgap/systems_file.py --describe "$1" || exit 1
    [ -z "${SETTINGS_PRESET:-}" ] || python3 -I -B scripts/airgap/presets.py --describe "$1" || exit 1
}

# Release values (map_values.py owns their refusals), helm lint and render checks.
# Writes $1/rosetta-release-values.yaml, $1/app-helm-render/, $1/agent-rendered.yaml.
preflight_render() {
    check_site_eval_arms
    map_app_values --out "$1/rosetta-release-values.yaml" --without-ingest-job
    helm lint charts/rosetta -f "$1/rosetta-release-values.yaml"
    # Disabled templates must not leave stale render output from an earlier run.
    rm -rf "$1/app-helm-render"
    helm template mainframe-rag charts/rosetta -f "$1/rosetta-release-values.yaml" \
        --namespace "$NAMESPACE" --output-dir "$1/app-helm-render"
    cat "$1"/app-helm-render/rosetta/templates/*.yaml > "$1/agent-rendered.yaml"
    fail_on_placeholders "$1/agent-rendered.yaml" agent
    check_agent_qdrant_key "$1/agent-rendered.yaml" agent
}

# Operator-created OpenObserve credentials (ADR-0006): key presence; values never printed.
require_openobserve_credentials() {
    [ "$OTEL_BUNDLED" = "1" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    for _oo_key in root-user-email root-user-password otlp-headers metrics-auth; do
        _oo_present=$($KC -n "$NAMESPACE" get secret openobserve-credentials \
            -o "go-template={{if index .data \"$_oo_key\"}}present{{end}}" 2>/dev/null) || _oo_present=""
        [ "$_oo_present" = present ] ||
            die "E_OPENOBSERVE_CREDENTIALS: Secret openobserve-credentials must exist with non-empty keys root-user-email, root-user-password, otlp-headers and metrics-auth"
    done
    # OpenObserve v1.2.0 panics at startup on a weak root password (crash-loop). The
    # value stays in a shell variable and reaches the checks on stdin, never argv or output.
    _oo_pw=$(_read_oo_secret_key root-user-password) || _oo_pw=""
    # Characters, not bytes (dash's ${#var} counts bytes): drop UTF-8 continuation bytes.
    _oo_len=$(printf '%s' "$_oo_pw" | LC_ALL=C tr -d '\200-\277' | wc -c)
    _oo_len=$((_oo_len + 0))
    if [ "$_oo_len" -lt 8 ] || [ "$_oo_len" -gt 128 ] ||
        ! printf '%s' "$_oo_pw" | LC_ALL=C grep -q '[a-z]' ||
        ! printf '%s' "$_oo_pw" | LC_ALL=C grep -q '[A-Z]' ||
        ! printf '%s' "$_oo_pw" | LC_ALL=C grep -q '[0-9]' ||
        ! printf '%s' "$_oo_pw" | LC_ALL=C grep -q '[^A-Za-z0-9]'; then
        unset _oo_pw _oo_len
        die "E_OPENOBSERVE_WEAK_PASSWORD: Secret openobserve-credentials key root-user-password must be 8-128 characters with a lowercase letter, an uppercase letter, a digit and a special character"
    fi
    unset _oo_pw _oo_len _oo_key _oo_present
}

# The Qdrant chart overrides, the one place that lists them: runs "$@" with them appended.
# Scope release (the deploy's render and upgrade) takes every override; scope sizes (the
# volume size check) leaves out the image, storage classes and pull secret: they set no field
# the check reads, and the chart parses image.tag as a version, so they could refuse a render
# the check must make. Both scopes keep one order.
with_qdrant_overrides() {
    _qo_scope=$1
    shift
    set -- "$@" -n "$NAMESPACE" -f charts/qdrant-openshift.values.yaml
    [ "$QDRANT_OPERATOR_SECRET_ENABLED" != "true" ] ||
        set -- "$@" -f charts/qdrant-operator-secret.values.yaml
    if [ "$_qo_scope" = release ]; then
        set -- "$@" --set-string "image.repository=$INTERNAL_REGISTRY/qdrant/qdrant" \
            --set-string "image.tag=$QDRANT_IMAGE_TAG" \
            --set-string "persistence.storageClassName=$STORAGE_CLASS" \
            --set-string "snapshotPersistence.storageClassName=$SNAPSHOT_STORAGE_CLASS"
    fi
    # Site sizing keys, as validate_helm_inputs checked them; unset keys add nothing.
    for _assignment in $_QDRANT_SIZING; do
        set -- "$@" --set-string "$_assignment"
    done
    [ -z "$QDRANT_EXTRA_VALUES" ] || set -- "$@" -f "$QDRANT_EXTRA_VALUES"
    if [ "$_qo_scope" = release ]; then
        if [ -n "${PULL_SECRET:-}" ]; then
            set -- "$@" --set-string "imagePullSecrets[0].name=$PULL_SECRET"
        else
            # values.yaml ships a placeholder pull-secret name; without a real secret
            # that placeholder must never reach the cluster (fail closed, not open).
            set -- "$@" --set "imagePullSecrets=null"
        fi
    fi
    unset _qo_scope _assignment
    "$@"
}

# with_qdrant_overrides release render_qdrant_release DIR: writes DIR/qdrant-rendered.yaml, checked.
render_qdrant_release() {
    _rq_dir=$1
    shift
    helm template "$QDRANT_RELEASE" "$CHART" -n "$NAMESPACE" "$@" > "$_rq_dir/qdrant-rendered.yaml" ||
        die "cannot render the Qdrant release for validation"
    _key_secret=""
    [ "$QDRANT_OPERATOR_SECRET_ENABLED" != "true" ] || _key_secret=$(qdrant_fullname)-apikey
    python3 scripts/airgap/check_qdrant_render.py "$INTERNAL_REGISTRY/qdrant/qdrant:" "$QDRANT_RELEASE" \
        ${_key_secret:+"$_key_secret"} < "$_rq_dir/qdrant-rendered.yaml" ||
        die "rendered Qdrant release refused (see above)"
    unset _key_secret
    unset _rq_dir
}

# With QDRANT_OPERATOR_SECRET_ENABLED the chart renders no key Secret. Helm deletes an object that
# leaves its release unless the LIVE object says keep, and Qdrant's keys would go with it: the
# Secret must exist, be whole and say keep before any change. No value is read.
require_qdrant_key_secret() {
    [ "$QDRANT_OPERATOR_SECRET_ENABLED" = "true" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _qk_name=$(qdrant_fullname)-apikey
    _qk_state=$(qdrant_key_secret_state) ||
        die "E_QDRANT_KEYS_UNREADABLE: cannot read Secret $_qk_name in namespace $NAMESPACE. Nothing was changed."
    case "$_qk_state" in
        "") die "E_QDRANT_KEYS_ABSENT: QDRANT_OPERATOR_SECRET_ENABLED=true needs Secret $_qk_name in namespace $NAMESPACE. Nothing was changed. Create it: sh scripts/airgap/qdrant_keys.sh create" ;;
        "whole keep "*) echo "==> Qdrant keys: read from Secret $_qk_name, which the operator owns" ;;
        "whole "*) die "E_QDRANT_KEYS_NOT_KEPT: Secret $_qk_name does not say helm.sh/resource-policy: keep, so Helm may delete it with the running keys when the chart stops rendering it. Nothing was changed. Keep the Secret and its keys: sh scripts/airgap/qdrant_keys.sh adopt" ;;
        *) die "E_QDRANT_KEYS_INCOMPLETE: Secret $_qk_name must hold non-empty api-key, read-only-api-key and local.yaml: a Qdrant pod still in the chart's form reads only local.yaml, and runs without authentication when it is missing. Nothing was changed. New keys, all three: sh scripts/airgap/qdrant_keys.sh rotate --confirm $_qk_name" ;;
    esac
    unset _qk_name _qk_state
}

# StatefulSet volume claim templates are immutable: the rendered sizes must equal the
# existing StatefulSet's. Writes $1/qdrant-size-probe.yaml, $1/qdrant-live-statefulset.json.
check_qdrant_volume_sizes() {
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _qv_dir=$1
    with_qdrant_overrides sizes helm template "$QDRANT_RELEASE" "$CHART" > "$_qv_dir/qdrant-size-probe.yaml" ||
        die "cannot render the Qdrant release for the volume size check"
    _sts=$(python3 scripts/airgap/check_qdrant_volumes.py --name < "$_qv_dir/qdrant-size-probe.yaml") ||
        die "cannot determine the Qdrant StatefulSet name from the render"
    _live=$($KC -n "$NAMESPACE" get statefulset "$_sts" -o json --ignore-not-found) ||
        die "cannot read the existing Qdrant StatefulSet"
    if [ -z "$_live" ]; then
        # No StatefulSet is fine only on a fresh install, never with an existing release.
        _rel=$(recorded_release "$QDRANT_RELEASE") ||
            die "cannot check for an existing Qdrant release"
        [ -z "$_rel" ] || die "the Qdrant release exists but its StatefulSet was not found; refusing to guess its volume sizes"
    fi
    printf '%s' "$_live" > "$_qv_dir/qdrant-live-statefulset.json"
    python3 scripts/airgap/check_qdrant_volumes.py "$_qv_dir/qdrant-live-statefulset.json" < "$_qv_dir/qdrant-size-probe.yaml" ||
        die "requested Qdrant volume sizes differ from the existing StatefulSet"
    unset _live _sts _rel _qv_dir
}

# The pod of the site's tools may not take the room in a quota that a rollout of the core needs (docs/deploy.md#site-tools-quota):
# without that room the new agent pod never starts, in this release or in the next. It is refused only when it would come for the first
# time: once its Deployment is there, and whenever a figure is missing, this only says so, because an optional part may not stop a
# repair of the core. Read-only; reads $1/agent-rendered.yaml and the Qdrant render of check_qdrant_volume_sizes.
check_quota_for_site_tools() {
    [ "$SITE_TOOLS_ENABLED" = "true" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _sq_rc=0
    _sq_read=yes
    _sq_text=""
    _sq_kinds=resourcequotas,deployments.apps,statefulsets.apps,pods
    # OpenShift's quota over several namespaces, where the cluster knows it. One that does not say what it knows may have such a quota.
    _sq_apis=$($KC api-resources -o name 2>/dev/null) || _sq_read=no
    ! printf '%s\n' "$_sq_apis" | grep -qx 'appliedclusterresourcequotas.quota.openshift.io' ||
        $KC -n "$NAMESPACE" get appliedclusterresourcequotas.quota.openshift.io --request-timeout=30s -o json > "$1/quota-over-namespaces.json" 2>/dev/null ||
        _sq_read=no
    $KC -n "$NAMESPACE" get "$_sq_kinds" --request-timeout=30s -o json > "$1/quota-live.json" 2>/dev/null || _sq_read=no
    if [ "$_sq_read" = yes ]; then _sq_text=$(python3 scripts/airgap/quota_room.py "$1" 2>/dev/null) || _sq_rc=$?; else _sq_rc=2; fi
    rm -f "$1/quota-live.json" "$1/quota-over-namespaces.json"
    case "$_sq_rc" in
        0) ;;
        3) die "E_QUOTA_SHORT: the namespace's quota does not hold this release together with the pod of the site's tools. Nothing was changed.
$_sq_text
Have the quota raised by what is short, make pods smaller (docs/deploy.md#site-sizing-keys), or set SITE_TOOLS_ENABLED=false." ;;
        4) echo "==> Notice: the namespace's quota does not hold this release together with the pod of the site's tools. That pod is there already, so the release goes on.
$_sq_text
If a rollout does not end, have the quota raised by what is short, or set SITE_TOOLS_ENABLED=false and deploy again (docs/deploy.md#site-tools-quota)" ;;
        *) echo "==> Notice: the namespace's quotas, or what runs in it, could not be read, so nobody checked whether they hold the pod of the site's tools beside a rollout of the agent. If one is short, the rollout does not end (docs/deploy.md#site-tools-quota)" ;;
    esac
    unset _sq_rc _sq_read _sq_kinds _sq_apis _sq_text
}

# With a models file only: the release's model settings and what changes against the running
# agent. Read-only; reads $1/agent-rendered.yaml.
preflight_models_file() {
    [ -n "${LLM_MODELS_FILE:-}" ] || return 0
    _mp_live=""
    if [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
        _mp_live=$($KC -n "$NAMESPACE" get deployment rag-agent --ignore-not-found -o json) ||
            die "cannot read Deployment rag-agent to compare its model settings"
    fi
    echo "==> Model settings of this release"
    printf '%s' "$_mp_live" | python3 scripts/airgap/models_report.py settings "$1/agent-rendered.yaml" || exit 1
    unset _mp_live
}

# The window the endpoint reports for each model, asked from the running agent pod: a configured
# window above it refuses; no answer to that question is "NOT verified", never a pass. Sets
# SERVED_WINDOW to "verified" when that is the answer for every model. No model: nothing to ask.
check_served_window() {
    SERVED_WINDOW=""
    [ -n "${LLM_MODEL_REASONING:-}" ] || return 0
    _sw_lines=""
    if [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
        _sw_base=$(printf '%s' "$LLM_BASE_URL" | sha256sum | awk '{print $1}')
        _sw_asked=$(export_operator_env; python3 scripts/airgap/models_report.py asked) || exit 1
        eval "set -- $_sw_asked"
        _sw_lines=$($KC -n "$NAMESPACE" exec -i deploy/rag-agent -c agent -- python3 -I - \
            "$_sw_base" "$@" < scripts/airgap/served_window.py 2>/dev/null) || _sw_lines=""
        [ -z "$_sw_lines" ] || printf '%s\n' "$_sw_lines" | grep -qv '^verified ' || SERVED_WINDOW=verified
    fi
    _sw_rc=0
    _sw_text=$(export_operator_env; python3 scripts/airgap/models_report.py window "$_sw_lines") || _sw_rc=$?
    [ "$_sw_rc" != 3 ] || die "$_sw_text"
    [ "$_sw_rc" = 0 ] || exit 1
    echo "    $_sw_text"
    unset _sw_base _sw_asked _sw_lines _sw_rc _sw_text
}

# Cluster state read after the render: Secret keys, ownership of rendered and disabled
# legacy objects, Route exposure, stored layout, volume sizes. Writes $1/app-*.json;
# deploy deletes what $1/app-disabled-cleanup.json lists only after its rollouts succeed.
preflight_cluster_state() {
    _pf_dir=$1
    require_gateway_secret_keys llm-api-key embed-api-key rerank-api-key
    require_openobserve_credentials
    require_secret_keys "${PULL_SECRET:-}" .dockerconfigjson
    # Operator-created Secrets: key presence only, values never read.
    [ "$FEEDBACK_ENABLED" != "true" ] || require_secret_keys "$FEEDBACK_SECRET" service-token
    [ "$OPENWEBUI_ENABLED" != "true" ] || require_secret_keys "$OPENWEBUI_SECRET" webui-secret-key oidc-client-secret
    require_qdrant_key_secret
    refuse_pending_helm
    # Adopt only first-party objects this render lists, never another release's or
    # controller's. Nothing here locks: deploy.sh takes the namespace's lock (change_lock.sh) after it.
    if [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
        $KC -n "$NAMESPACE" get -f "$_pf_dir/agent-rendered.yaml" --ignore-not-found -o json > "$_pf_dir/app-existing.json"
        python3 scripts/airgap/check_app_ownership.py "$NAMESPACE" < "$_pf_dir/app-existing.json"

        # The limit of who reads which manual ends only on purpose: a lost key would open every document without a word.
        if [ -z "${MANUAL_ACCESS_FILE:-}" ] && [ "$MANUAL_ACCESS_OFF_CONFIRMED" != true ] &&
            grep -Eq '"name": *"MANUAL_ACCESS"' "$_pf_dir/app-existing.json"; then
            die "E_MANUAL_ACCESS_OFF: the running agent limits who may read which manuals, and these settings have no MANUAL_ACCESS_FILE: everybody who can sign in would read every document. Nothing was changed. Set the key again, or, if that is meant, run this command once with MANUAL_ACCESS_OFF_CONFIRMED=true before it (docs/deploy.md#manual-access-off)"
        fi

        # Objects omitted from the first Helm release never enter its history: inspect the
        # fixed legacy inventory; failed discovery or reads stop the deploy.
        _app_apis=$($KC api-resources -o name) || die "cannot discover optional application APIs"
        set --
        # Jaeger (ADR-0006) and the console Route's ServiceAccount and Route (ADR-0018)
        # are retired; PVCs are never cleanup members.
        set -- "$@" deployment.apps/jaeger service/jaeger configmap/jaeger-config serviceaccount/rag-agent
        if printf '%s\n' "$_app_apis" | grep -qx 'routes.route.openshift.io'; then
            set -- "$@" route.route.openshift.io/rag-agent
        fi
        if [ "$#" -gt 0 ]; then
            $KC -n "$NAMESPACE" get "$@" --ignore-not-found -o json > "$_pf_dir/app-disabled-existing.json"
        else
            printf '%s\n' '{"apiVersion":"v1","kind":"List","items":[]}' > "$_pf_dir/app-disabled-existing.json"
        fi
        # OpenShift's namespace admin role has no monitoring.coreos.com rights: Forbidden is a
        # notice (metrics-only object this identity could not remove); other failures stop.
        # The client's text is not echoed (it can carry identities).
        if [ "$SERVICEMONITOR_DEPLOY" != "1" ] &&
            printf '%s\n' "$_app_apis" | grep -qx 'servicemonitors.monitoring.coreos.com'; then
            if _sm_err=$($KC -n "$NAMESPACE" get servicemonitor.monitoring.coreos.com/rag-agent \
                --ignore-not-found -o json 2>&1 >"$_pf_dir/app-disabled-servicemonitor.json"); then
                python3 - "$_pf_dir/app-disabled-existing.json" "$_pf_dir/app-disabled-servicemonitor.json" \
                    > "$_pf_dir/app-disabled-merged.json" <<'PY' || die "cannot merge disabled application resources"
import json, sys
items = []
for path in sys.argv[1:]:
    with open(path) as f:
        raw = f.read()
    if raw.strip():
        doc = json.loads(raw)
        items += doc.get('items', []) if doc.get('kind') == 'List' else [doc]
json.dump({'apiVersion': 'v1', 'kind': 'List', 'items': items}, sys.stdout)
PY
                mv "$_pf_dir/app-disabled-merged.json" "$_pf_dir/app-disabled-existing.json"
            else
                case "$_sm_err" in
                    *"(Forbidden)"*)
                        echo "==> Notice: this identity may not read ServiceMonitors (Forbidden); a leftover ServiceMonitor rag-agent from an earlier metrics-enabled release is NOT checked or removed. Remove it with a monitoring-capable identity if one exists." ;;
                    *) die "cannot read disabled ServiceMonitor rag-agent (unexpected client error)" ;;
                esac
            fi
            unset _sm_err
        fi
        python3 scripts/airgap/check_app_ownership.py "$NAMESPACE" --disabled \
            < "$_pf_dir/app-disabled-existing.json" > "$_pf_dir/app-disabled-cleanup.json"

        # No Route may reach the unauthenticated agent port, Qdrant or the feedback store;
        # rag-openwebui only through its own Route.
        check_route_exposure "${ROUTE_DESTINATION_CA_FILE:-}"
        unset _app_apis
    fi

    if [ -n "$QDRANT_EXTRA_VALUES" ]; then
        require_ci_rehearsal QDRANT_EXTRA_VALUES "$QDRANT_SIZING_KEYS"
        [ -f "$QDRANT_EXTRA_VALUES" ] || die "QDRANT_EXTRA_VALUES file not found: $QDRANT_EXTRA_VALUES"
    fi

    # Before the first cluster change: an unservable stored layout refuses with the
    # maintenance-window steps, not at the agent rollout after the upgrades.
    check_stored_layout

    check_qdrant_volume_sizes "$_pf_dir"
    check_quota_for_site_tools "$_pf_dir"
    preflight_models_file "$_pf_dir"
    check_served_window
    show_manual_access
    unset _pf_dir
}
