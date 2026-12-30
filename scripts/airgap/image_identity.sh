#!/bin/sh
# Image identity helpers, sourced after common.sh by pack/load/deploy/ingest/generations. Identity is
# the per-role CONFIG digest in the signed MANIFEST: registries may re-serialize manifests
# (docs/deploy.md, "Image identity across archive and registry formats"). The Qdrant chart
# cannot take a digest (it appends -unprivileged to the tag), so its pods are checked after rollout.

# `skopeo inspect` takes fewer options than `skopeo copy`: forward only SKOPEO_ARGS'
# registry-access options (--dest- prefix dropped) so read-backs reach the registry like the push.
inspect_args() {
    _ia=""
    _ia_take=0
    # shellcheck disable=SC2086
    for _t in ${SKOPEO_ARGS:-}; do
        if [ "$_ia_take" = 1 ]; then _ia="$_ia $_t"; _ia_take=0; continue; fi
        _n=${_t#--}
        _n=${_n#dest-}
        case "$_t" in
            --*) ;;
            *) continue ;;
        esac
        case "$_n" in
            authfile=*|creds=*|cert-dir=*|tls-verify=*|registry-token=*|no-creds) _ia="$_ia --$_n" ;;
            authfile|creds|cert-dir|registry-token) _ia="$_ia --$_n"; _ia_take=1 ;;
        esac
    done
    if [ "${INSECURE_REGISTRY:-false}" = "true" ]; then
        _ia="$_ia --tls-verify=false"
    fi
    printf '%s' "$_ia"
}

# $1 = oci-archive member, $2 = file receiving its verified manifest bytes, $3 = "repack" to write the
# member again first, so that the same image is the same file in every bundle. Prints the platform manifest digest; reads the layout itself so skopeo never unpacks the archive.
archive_manifest() {
    _am_rc=0
    _am_digest=$(python3 -I scripts/airgap/image_manifest.py "${3:-archive}" "$1" "$2") || _am_rc=$?
    case "$_am_rc" in
        0) printf '%s' "$_am_digest" ;;
        6) die "$(basename "$1"): an image blob is missing or does not match its digest — wrong image bytes; do not trust this bundle" ;;
        *) die "$(basename "$1") is not a single-image oci-archive — repack the bundle with this release's pack.sh" ;;
    esac
}

# $1 = manifest file written by archive_manifest. Prints its image config digest.
archive_config_digest() {
    python3 -I scripts/airgap/image_manifest.py config < "$1" ||
        die "archive manifest $(basename "$1") has no usable image config digest"
}

# Release path: a packed MANIFEST and no dry-run; otherwise tag-only references, with a notice.
image_identity_enforced() {
    [ -n "${MANIFEST:-}" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ]
}

# $1 = role (qdrant|agent|ingest|openobserve|otelcol|openwebui|openwebui_proxy|decompiler). Prints the registry ref.
image_role_ref() {
    case "$1" in
        qdrant) echo "$INTERNAL_REGISTRY/qdrant/qdrant:${QDRANT_IMAGE_TAG}-unprivileged" ;;
        agent) echo "$INTERNAL_REGISTRY/rosetta-agent:$IMAGE_SHA" ;;
        ingest) echo "$INTERNAL_REGISTRY/rosetta-ingest:$IMAGE_SHA" ;;
        openobserve) echo "$INTERNAL_REGISTRY/openobserve/openobserve:v1.2.0" ;;
        otelcol) echo "$INTERNAL_REGISTRY/otel/opentelemetry-collector-contrib:0.160.0" ;;
        openwebui) echo "$INTERNAL_REGISTRY/rosetta-openwebui:v0.13.4-slim" ;;
        openwebui_proxy) echo "$INTERNAL_REGISTRY/nginxinc/nginx-unprivileged:1.30.6-alpine" ;;
        decompiler)
            _ir_tag=$(python3 -I scripts/airgap/decompiler_image.py) || die "the tag of the decompiler's image cannot be read from its sources"
            echo "$INTERNAL_REGISTRY/rosetta-decompiler:$_ir_tag" ;;
        *) die "unknown image role: $1" ;;
    esac
}

# Asks the registry for the image under a role's tag. Sets _vr_ref; _vr_rc: 0 the packed config digest, 3 no image was
# read, 4 not a single image, else another one; _vr_said, skopeo's own words; and _vr_digest. The caller judges.
ask_registry_role() {
    _vr_ref=$(image_role_ref "$1")
    _vr_expected=$(release_fact fact "$MANIFEST" "${1}_config_digest") || _vr_expected=""
    [ -n "$_vr_expected" ] || die "packed MANIFEST has no ${1}_config_digest — repack the bundle with this release's pack.sh; the registry image cannot be verified"
    _vr_tmp=$(mktemp) || die "cannot create a temporary file"
    _vr_rc=0
    # shellcheck disable=SC2046
    _vr_said=$(skopeo inspect --raw $(inspect_args) "docker://$_vr_ref" 2>&1 > "$_vr_tmp") || _vr_rc=3
    [ "$_vr_rc" != 0 ] ||
        _vr_digest=$(python3 -I scripts/airgap/image_manifest.py registry "$_vr_tmp" "$_vr_expected") || _vr_rc=$?
    rm -f "$_vr_tmp"
}

# Requires the packed config digest at the registry tag; exports IMAGE_DIGEST_<ROLE>.
verify_registry_role() {
    ask_registry_role "$1"
    _vr_upper=$(printf '%s' "$1" | tr 'a-z' 'A-Z')
    [ -z "$_vr_said" ] || printf '%s\n' "$_vr_said" >&2
    _vr_do=""
    [ "$1" != decompiler ] || _vr_do=". Put decompiler-image.tar of this release into dist/ and run airgap:load, or set DECOMPILER_ENABLED=false"
    case "$_vr_rc" in
        0) ;;
        3) die "cannot read back registry image $_vr_ref — it is not verified; load the bundle or fix registry access$_vr_do" ;;
        4) die "registry image $_vr_ref is not a single-image manifest — a tag must resolve to exactly the packed image" ;;
        *) die "registry image $_vr_ref is not the packed image (config digest differs from the signed MANIFEST) — the tag was swapped or never loaded; nothing was deployed$_vr_do" ;;
    esac
    export "IMAGE_DIGEST_${_vr_upper}=$_vr_digest"
    echo "==> registry image verified: $_vr_ref@$_vr_digest"
}

# A caller sets this after sourcing (prove.sh) to keep the listing verify_running_images judged;
# it is cleared here so that it never comes from the environment.
RUNNING_INVENTORY=""

# Every image the application release renders, from the resolve_* selections: OpenObserve with
# bundled tracing (ADR-0006), otelcol when also metrics on. Sets DEPLOY_IMAGES (registry
# read-back), RUNNING_IMAGES (workloads bound to those digests after rollout) and LATE_IMAGES
# (the gateways, the bridge and the goals' worker: they run the agent image and deploy binds each
# after its own, later rollout; and the decompiler, an image of its own). The feedback pod runs the agent image: no extra registry read-back, but its
# own StatefulSet is bound to the verified agent digest.
select_release_images() {
    DEPLOY_IMAGES="qdrant agent"
    [ "$OTEL_BUNDLED" != "1" ] || DEPLOY_IMAGES="$DEPLOY_IMAGES openobserve"
    [ "$OTEL_COLLECTOR" != "1" ] || DEPLOY_IMAGES="$DEPLOY_IMAGES otelcol"
    [ "$OPENWEBUI_ENABLED" != "true" ] || DEPLOY_IMAGES="$DEPLOY_IMAGES openwebui openwebui_proxy"
    RUNNING_IMAGES=$DEPLOY_IMAGES
    [ "$FEEDBACK_ENABLED" != "true" ] || RUNNING_IMAGES="$RUNNING_IMAGES feedback"
    LATE_IMAGES=""
    [ "$SPLUNK_GATEWAY_ENABLED" != "true" ] || LATE_IMAGES="$LATE_IMAGES splunk_gateway"
    [ "$GITLAB_GATEWAY_ENABLED" != "true" ] || LATE_IMAGES="$LATE_IMAGES gitlab_gateway"
    [ "$ZOS_READ_ENABLED" != "true" ] || LATE_IMAGES="$LATE_IMAGES$(zos_bridge_roles)"
    [ -z "$(goals_secret)" ] || LATE_IMAGES="$LATE_IMAGES goals"
    if [ "$DECOMPILER_ENABLED" = "true" ]; then
        DEPLOY_IMAGES="$DEPLOY_IMAGES decompiler"
        LATE_IMAGES="$LATE_IMAGES decompiler"
    fi
}

# The z/OS bridge's role, or one for each connector of the systems file: zos_bridge.ID.
zos_bridge_roles() {
    if [ -z "${AIRGAP_SYSTEMS:-}" ]; then
        printf ' zos_bridge'
    else
        zos_connectors | sed 's/^rag-mcp-ftp-\([^ ]*\).*/ zos_bridge.\1/' | tr -d '\n'
    fi
}

# $1 = a role of LATE_IMAGES, or "zos_bridge." for any connector of the systems file: whether this
# release runs it.
release_runs() {
    case " $LATE_IMAGES " in
        *" $1 "*) return 0 ;;
        *" zos_bridge."*) [ "$1" != zos_bridge. ] || return 0 ;;
    esac
    return 1
}

# $@ = roles to verify before any cluster change.
verify_registry_images() {
    # Digests only ever come from this verification, never from the caller's environment.
    unset IMAGE_DIGEST_QDRANT IMAGE_DIGEST_AGENT IMAGE_DIGEST_INGEST IMAGE_DIGEST_OPENOBSERVE IMAGE_DIGEST_OTELCOL IMAGE_DIGEST_OPENWEBUI IMAGE_DIGEST_OPENWEBUI_PROXY IMAGE_DIGEST_DECOMPILER
    if ! image_identity_enforced; then
        echo "Notice: images are referenced by tag and not release-verified (dry-run or no packed MANIFEST)" >&2
        return 0
    fi
    command -v skopeo >/dev/null 2>&1 || die "skopeo is required to verify registry image identity"
    command -v python3 >/dev/null 2>&1 || die "python3 is required to verify registry image identity"
    for _vi_role in "$@"; do
        verify_registry_role "$_vi_role"
    done
}

# After rollout: bind each role to its current workload/controller and check
# every required replica/container. $@ = roles (same set as registry checks).
verify_running_images() {
    image_identity_enforced || return 0
    _vp_pairs=""
    for _vp_role in "$@"; do
        # A role without an image of its own runs the agent image, in its own workload (check_pod_images.py).
        _vp_src=$_vp_role
        (image_role_ref "$_vp_role") >/dev/null 2>&1 || _vp_src=agent
        _vp_upper=$(printf '%s' "$_vp_src" | tr 'a-z' 'A-Z')
        eval "_vp_digest=\${IMAGE_DIGEST_${_vp_upper}:-}"
        [ -n "$_vp_digest" ] || die "internal: no verified digest for $_vp_role"
        _vp_ref=$(image_role_ref "$_vp_src")
        _vp_pairs="$_vp_pairs $_vp_role=${_vp_ref%:*}@$_vp_digest"
    done
    _vp_tmp=$(mktemp) || die "cannot create a temporary file"
    $KC -n "$NAMESPACE" get deployments,statefulsets,replicasets,pods -o json > "$_vp_tmp" || { rm -f "$_vp_tmp"; die "cannot read workloads and pods to verify the running image identity"; }
    [ -z "$RUNNING_INVENTORY" ] || cp "$_vp_tmp" "$RUNNING_INVENTORY"
    _vp_rc=0
    # shellcheck disable=SC2086
    python3 -I scripts/airgap/check_pod_images.py "$NAMESPACE" "$QDRANT_RELEASE" $_vp_pairs < "$_vp_tmp" || _vp_rc=$?
    rm -f "$_vp_tmp"
    [ "$_vp_rc" -eq 0 ] || die "running pods do not use the verified registry images"
}
