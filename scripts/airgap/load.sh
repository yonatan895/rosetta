#!/bin/sh
# AIR-GAP SIDE: verify member checksums, load the packed images,
# push to the internal registry under the SAME names and SHA tags.
#
#   sh scripts/tools/run-task.sh airgap:load
#
# Run from inside the clone of repo.bundle (see README). The packed artifacts
# may sit in ./dist or the unpack directory (parent). No cloning happens here:
# clone is the operator's step. Registry credentials: `skopeo login
# $INTERNAL_REGISTRY` (or a logged-in podman credential store) before running.

. "$(dirname -- "$0")/common.sh"
. "$(dirname -- "$0")/image_identity.sh"

enforce_product_rules
resolve_aliases
require_env INTERNAL_REGISTRY IMAGE_SHA
command -v skopeo >/dev/null 2>&1 || die "skopeo is required on the air-gap bastion"
command -v python3 >/dev/null 2>&1 || die "python3 is required on the air-gap bastion"

# Packed artifacts: unpacked in the current directory or the parent (the docs
# flow unpacks next to the clone), or specified by AIRGAP_BUNDLE_DIR.
ARTDIR=""
if [ -n "${AIRGAP_BUNDLE_DIR:-}" ] && [ -f "$AIRGAP_BUNDLE_DIR/SHA256SUMS" ]; then
    ARTDIR="$AIRGAP_BUNDLE_DIR"
elif [ -f dist/SHA256SUMS ]; then
    ARTDIR=dist
elif [ -f ../SHA256SUMS ]; then
    ARTDIR=..
elif [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
    die "packed artifacts not found — unpack the sneakernet tarball next to this clone (tar xf qdrant-pdf-rag-<sha>.tar)"
else
    ARTDIR=dist
fi
case "$ARTDIR" in
    /*) ;;
    *) ARTDIR="$(pwd)/$ARTDIR" ;;
esac

# Optional members (Open WebUI and its allow-list proxy, ADR-0007; the decompiler) are not in every
# release. Workspace upgrades retain old archives, so only
# the current signed inventory selects them; every selected member is verified below.
# The retired console sidecar (oauth-proxy-image.tar, ADR-0018) is never loaded, even
# when a bundle derived from an older base still lists it.
# The list is read once, here. A list the reader refuses stops a dry-run now and
# a real run after the signature check below, so a tampered list still reads as
# a failed signature.
OPENWEBUI_TAR=""
OPENWEBUI_PROXY_TAR=""
DECOMPILER_TAR=""
SUMS_REFUSED=0
LISTED_MEMBERS=" "
PRESENT=""
LEFT_OUT=" "
NL='
'
if [ -f "$ARTDIR/SHA256SUMS" ]; then
    _listed=$(release_fact names "$ARTDIR/SHA256SUMS") || SUMS_REFUSED=1
    # The lines to check here. A platform image whose file is not here is in none of them, and is left
    # out: the registry has to hold it (check_image_digest). Every other listed file must be here.
    PRESENT=$(release_fact present "$ARTDIR/SHA256SUMS" "$ARTDIR") || SUMS_REFUSED=1
    for member in $_listed; do
        LISTED_MEMBERS="$LISTED_MEMBERS$member "
        case "$PRESENT$NL" in *"  $member$NL"*) ;; *) LEFT_OUT="$LEFT_OUT$member " ;; esac
        case "$member" in
            openwebui-image.tar) OPENWEBUI_TAR=$member ;;
            openwebui-proxy-image.tar) OPENWEBUI_PROXY_TAR=$member ;;
            decompiler-image.tar) DECOMPILER_TAR=$member ;;
        esac
    done
elif [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    [ ! -f "$ARTDIR/openwebui-image.tar" ] || OPENWEBUI_TAR="openwebui-image.tar"
    [ ! -f "$ARTDIR/openwebui-proxy-image.tar" ] || OPENWEBUI_PROXY_TAR="openwebui-proxy-image.tar"
    [ ! -f "$ARTDIR/decompiler-image.tar" ] || DECOMPILER_TAR="decompiler-image.tar"
fi
refuse_sums() {
    die "SHA256SUMS is not the checksum list this release writes (each line: 64 lowercase hex characters, two spaces, one member name; each member once) — do not trust this bundle; nothing was pushed"
}
left_out() {
    case "$LEFT_OUT" in *" $1 "*) return 0 ;; esac
    return 1
}
# While the decompiler is off nothing runs its image: a file that stayed behind is no question to the registry.
_decompiler_on=$(bool_flag DECOMPILER_ENABLED false)
if [ -n "$DECOMPILER_TAR" ] && left_out "$DECOMPILER_TAR" && [ "$_decompiler_on" != true ]; then
    echo "==> $DECOMPILER_TAR is not in the bundle and not needed while DECOMPILER_ENABLED is false"
    LEFT_OUT="${LEFT_OUT%% "$DECOMPILER_TAR" *} ${LEFT_OUT#* "$DECOMPILER_TAR" }"
    DECOMPILER_TAR=""
fi
LOADED_COUNT=5
[ -n "$OPENWEBUI_TAR" ] && LOADED_COUNT=$((LOADED_COUNT + 1))
[ -n "$OPENWEBUI_PROXY_TAR" ] && LOADED_COUNT=$((LOADED_COUNT + 1))
[ -n "$DECOMPILER_TAR" ] && LOADED_COUNT=$((LOADED_COUNT + 1))
LEFT_OUT_COUNT=0
for member in $LEFT_OUT; do LEFT_OUT_COUNT=$((LEFT_OUT_COUNT + 1)); done
LOADED_COUNT=$((LOADED_COUNT - LEFT_OUT_COUNT))
dryrun_copy() {
    if left_out "$1"; then
        echo "[dryrun] $1 is not in the bundle: the registry has to hold the signed image as $2"
    else
        echo "[dryrun] skopeo copy oci-archive:$ARTDIR/$1 docker://$2"
    fi
}

if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    [ "$SUMS_REFUSED" = 0 ] || refuse_sums
    echo "==> [dryrun] Member checksum verification skipped"
    dryrun_copy "qdrant-image.tar" "$INTERNAL_REGISTRY/qdrant/qdrant:v1.19.2-unprivileged"
    dryrun_copy "openobserve-image.tar" "$INTERNAL_REGISTRY/openobserve/openobserve:v1.2.0"
    dryrun_copy "otelcol-image.tar" "$INTERNAL_REGISTRY/otel/opentelemetry-collector-contrib:0.160.0"
    dryrun_copy "app-ingest-$IMAGE_SHA.tar" "$INTERNAL_REGISTRY/rosetta-ingest:$IMAGE_SHA"
    dryrun_copy "app-agent-$IMAGE_SHA.tar" "$INTERNAL_REGISTRY/rosetta-agent:$IMAGE_SHA"
    if [ -n "$OPENWEBUI_TAR" ]; then
        dryrun_copy "$OPENWEBUI_TAR" "$INTERNAL_REGISTRY/rosetta-openwebui:v0.13.4-slim"
    fi
    if [ -n "$OPENWEBUI_PROXY_TAR" ]; then
        dryrun_copy "$OPENWEBUI_PROXY_TAR" "$INTERNAL_REGISTRY/nginxinc/nginx-unprivileged:1.30.6-alpine"
    fi
    if [ -n "$DECOMPILER_TAR" ]; then
        dryrun_copy "$DECOMPILER_TAR" "$(image_role_ref decompiler)"
    fi
    echo "Notice: registry image identity not release-verified (dry-run pushes nothing and reads no registry)"
    echo ""
    echo "Loaded $LOADED_COUNT images into $INTERNAL_REGISTRY (dry-run)."
    next_step "sh scripts/tools/run-task.sh airgap:deploy"
    exit 0
fi

echo "==> Verify bundle signature, then member checksums"
command -v openssl >/dev/null 2>&1 || die "openssl is required to verify the bundle signature"
for sigfile in sneakernet-signing.pub SHA256SUMS.sig; do
    [ -f "$ARTDIR/$sigfile" ] || die "$sigfile not found in $ARTDIR — unpack the sneakernet tarball first"
done
check_trusted_pub "$ARTDIR"
(cd "$ARTDIR" && openssl dgst -sha256 -verify sneakernet-signing.pub -signature SHA256SUMS.sig SHA256SUMS >/dev/null) \
    || die "SHA256SUMS signature verification failed — do not trust this bundle"
[ "$SUMS_REFUSED" = 0 ] || refuse_sums
printf '%s\n' "$PRESENT" | (cd "$ARTDIR" && sha256sum -c -) || {
    _bad=$(printf '%s\n' "$PRESENT" | while IFS= read -r _line; do
        (cd "$ARTDIR" && printf '%s\n' "$_line" | sha256sum -c - >/dev/null 2>&1) || printf ' %s' "${_line#*  }"
    done)
    # No file is under /dev/null, so this list has every file that may never be left out.
    _must=$(release_fact present "$ARTDIR/SHA256SUMS" /dev/null)
    _may=""
    for member in $_bad; do
        case "$_must$NL" in *"  $member$NL"*) ;; *) _may="$_may $member" ;; esac
    done
    [ -z "$_may" ] || _may=" If your registry holds the image already, you may delete$_may instead: airgap:load then asks the registry for it."
    die "missing, empty or damaged:$_bad. Transfer each again into $ARTDIR.$_may Nothing was pushed."
}

image_format=$(release_fact fact "$ARTDIR/MANIFEST.txt" image_format) || image_format=""
[ "$image_format" = oci-archive ] || \
    die "bundle image format is not oci-archive (a docker-archive bundle from an older release, or an unknown format) — load an older approved release with that release's own bootstrap.sh and load.sh in a separate workspace; nothing was pushed"

packed_sha=$(release_fact fact "$ARTDIR/MANIFEST.txt" sha) || packed_sha=""
[ "$IMAGE_SHA" = "$packed_sha" ] || \
    die "IMAGE_SHA=$IMAGE_SHA does not match the packed MANIFEST sha ($packed_sha) — wrong SHA for this sneakernet bundle"
# Loading B images with A scripts checked out must fail before any push.
MANIFEST="$ARTDIR/MANIFEST.txt" check_checkout_sha
# A gap bundle loads only as a declared rehearsal or promotion: a
# rehearsal never pushes a changed fixed tag onto the installed registry path.
check_gap_release_stage "$ARTDIR/MANIFEST.txt"

# Task is a signed host artifact, never an image to push. Require its members
# even if a malformed, signed checksum list omitted them.
for member in task_linux_amd64.tar.gz task-pin.txt task-LICENSE; do
    case "$LISTED_MEMBERS" in
        *" $member "*) ;;
        *) die "Task member missing from SHA256SUMS: $member" ;;
    esac
done
cmp -s "$ARTDIR/task-pin.txt" "$REPO_ROOT/scripts/tools/task-pin.txt" || die "bundled Task pin differs from approved workspace"
. "$REPO_ROOT/scripts/tools/task-artifact.sh"
task_read_pin "$ARTDIR/task-pin.txt"
task_verify_archive "$ARTDIR/$TASK_ASSET"
task_check_manifest "$ARTDIR/MANIFEST.txt"
printf '%s  %s\n' "$TASK_LICENSE_SHA256" "$ARTDIR/task-LICENSE" | sha256sum -c - >/dev/null || die "Task license checksum mismatch"

VERIFY_TMP=$(mktemp -d)
trap 'rm -rf "$VERIFY_TMP"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Digest binding: every image must equal the MANIFEST-recorded digest. One
# verified read of the OCI layout (every blob's size and sha256 against its
# descriptor) yields the manifest bytes that the post-push check reuses.
# A member that is not here is the registry's to prove (check_left_out).
check_image_digest() {
    _tar=$1
    _key=$2
    ! left_out "$_tar" || return 0
    _raw="$VERIFY_TMP/$_tar.manifest"
    _expected=$(release_fact fact "$ARTDIR/MANIFEST.txt" "$_key") || _expected=""
    [ -n "$_expected" ] || die "MANIFEST.txt has no $_key entry"
    _actual=$(archive_manifest "$ARTDIR/$_tar" "$_raw")
    [ "$_actual" = "$_expected" ] || \
        die "$_tar digest $_actual does not match MANIFEST $_key ($_expected) — wrong image bytes"
    # The config digest is what deploy/ingest later verify the registry against:
    # it must be present and be this archive's image config.
    _cfgkey="${_key%_digest}_config_digest"
    _cfg=$(release_fact fact "$ARTDIR/MANIFEST.txt" "$_cfgkey") || _cfg=""
    [ -n "$_cfg" ] || die "MANIFEST.txt has no $_cfgkey entry — repack the bundle with this release's pack.sh"
    [ "$(archive_config_digest "$_raw")" = "$_cfg" ] || \
        die "$_tar image config does not match MANIFEST $_cfgkey — wrong image bytes"
}
check_image_digest qdrant-image.tar qdrant_digest
check_image_digest openobserve-image.tar openobserve_digest
check_image_digest otelcol-image.tar otelcol_digest
check_image_digest "app-ingest-$IMAGE_SHA.tar" ingest_digest
check_image_digest "app-agent-$IMAGE_SHA.tar" agent_digest
if [ -n "$OPENWEBUI_TAR" ]; then
    check_image_digest "$OPENWEBUI_TAR" openwebui_digest
fi
if [ -n "$OPENWEBUI_PROXY_TAR" ]; then
    check_image_digest "$OPENWEBUI_PROXY_TAR" openwebui_proxy_digest
fi
if [ -n "$DECOMPILER_TAR" ]; then
    check_image_digest "$DECOMPILER_TAR" decompiler_digest
    # The tag is computed here and signed there: another one would push an image that no deploy asks for.
    MANIFEST="$ARTDIR/MANIFEST.txt" require_decompiler_image
fi

# Before anything is pushed: the image under the tag of each left-out member has the signed config digest, as
# deploy asks again later. Each more file can cost a site another transfer, so all are asked for and one refusal
# names them all. A registry that cannot be reached, or refuses the login, is asked once: it told nothing.
QDRANT_IMAGE_TAG=v1.19.2
check_left_out() {
    _found=""
    _needed=""
    _untold=""
    _unasked=""
    _access=""
    MANIFEST="$ARTDIR/MANIFEST.txt"
    for _tar in $LEFT_OUT; do
        if [ -n "$_access" ]; then
            _unasked="$_unasked $_tar"
            continue
        fi
        echo "==> $_tar is not in the bundle; asking the registry for the signed image"
        ask_registry_role "$(printf '%s' "${_tar%-image.tar}" | tr - _)"
        _cause=""
        case "$_vr_rc" in
            0) echo "==> registry image verified: $_vr_ref@$_vr_digest"; continue ;;
            3) case "$_vr_said" in
                   *"pinging container registry"*) _access="the registry could not be reached, or skopeo could not use its answer (a certificate, a proxy)" ;;
                   *"authentication required"*|*"invalid username/password"*) _access="the registry did not accept the login, or there is none" ;;
                   *"manifest unknown"*|*"name unknown"*|*"repository name not known to registry"*) _cause="the registry has no image $_vr_ref" ;;
               esac ;;
            4) _cause="$_vr_ref is not a single image" ;;
            5) _cause="$_vr_ref is another image" ;;
            *) die "cannot compare $_vr_ref with the signed MANIFEST (line above); nothing was pushed" ;;
        esac
        if [ -n "$_cause" ]; then
            _needed="$_needed $_tar"
            _found="$_found    $_tar: $_cause$NL"
            continue
        fi
        printf '%s\n' "${_vr_said:-skopeo failed without a word}" >&2
        if [ -n "$_access" ]; then
            _unasked=" $_tar"
        else
            _untold="$_untold $_tar"
        fi
    done
    [ -n "$_needed$_untold$_unasked" ] || return 0
    _advice=""
    [ -z "$_access" ] || _advice="$_access (skopeo's words above). That does not say which of these files you need:$_unasked. Repair the access first.$NL"
    [ -z "$_needed" ] || _advice="${_advice}the registry does not hold the signed image of each file that is not in the bundle:$NL${_found}Put$_needed of this release into $ARTDIR. First check that an earlier release was loaded into $INTERNAL_REGISTRY: with a wrong INTERNAL_REGISTRY every image is missing.$NL"
    [ -z "$_untold" ] || _advice="${_advice}skopeo's words above do not tell whether the registry holds the images of$_untold. Clear that up with the registry's owner, or put the files into $ARTDIR.$NL"
    die "${_advice}Then run airgap:load again; nothing was pushed."
}
check_left_out

# skopeo ignores TMPDIR when unpacking an oci-archive (/var/tmp unless --tmpdir). The site
# bastion may only have a writable work dir: before the first push, require the selected
# directory to be writable and hold the largest member (at least 0.3 GB).
check_skopeo_tmpdir() {
    _tmpdir=/var/tmp
    _tmpdir_next=0
    # shellcheck disable=SC2086
    for _arg in ${SKOPEO_ARGS:-}; do
        if [ "$_tmpdir_next" = 1 ]; then
            _tmpdir=$_arg
            _tmpdir_next=0
            continue
        fi
        case "$_arg" in
            --tmpdir) _tmpdir_next=1 ;;
            --tmpdir=*) _tmpdir=${_arg#--tmpdir=} ;;
        esac
    done
    [ "$_tmpdir_next" = 0 ] || \
        die "SKOPEO_ARGS has --tmpdir without a directory — give it a writable directory with room for the largest image member; nothing was pushed"
    _required_bytes=314572800
    for _member in qdrant-image.tar openobserve-image.tar otelcol-image.tar \
                   "app-ingest-$IMAGE_SHA.tar" "app-agent-$IMAGE_SHA.tar" $OPENWEBUI_TAR $OPENWEBUI_PROXY_TAR $DECOMPILER_TAR; do
        ! left_out "$_member" || continue
        _member_bytes=$(wc -c < "$ARTDIR/$_member")
        [ "$_member_bytes" -le "$_required_bytes" ] || _required_bytes=$_member_bytes
    done
    _required_kb=$(( (_required_bytes + 1023) / 1024 ))
    _tmpdir_fail=1
    if [ -d "$_tmpdir" ] && [ -w "$_tmpdir" ]; then
        _free_kb=$(df -Pk "$_tmpdir" 2>/dev/null | awk 'NR == 2 {print $4}')
        case "$_free_kb" in
            ''|*[!0-9]*) ;;
            *) [ "$_free_kb" -ge "$_required_kb" ] && _tmpdir_fail=0 ;;
        esac
    fi
    [ "$_tmpdir_fail" = 0 ] || \
        die "skopeo temporary directory from SKOPEO_ARGS --tmpdir (default /var/tmp) is missing, not writable, or has less than 0.3 GB (or the largest image member) free — point --tmpdir at a writable directory with room for the largest member; nothing was pushed"
}
check_skopeo_tmpdir

# `skopeo copy` exiting 0 does not prove what the tag resolves to: read it back and
# require the packed config digest and layer count (identity: image_identity.sh). Prints
# the verified manifest digest as the `repo@digest` pin; a tag alone is never accepted.
verify_registry_image() {
    _vtar=$1
    _vdst=$2
    _vkey=$3
    _vexpected=$(release_fact fact "$ARTDIR/MANIFEST.txt" "$_vkey") || _vexpected=""
    # shellcheck disable=SC2046
    skopeo inspect --raw $(inspect_args) "docker://$_vdst" > "$VERIFY_TMP/registry.raw" || \
        die "cannot read back registry image $_vdst after the push — it is not verified; fix registry access and rerun"
    _vrc=0
    _vdigest=$(python3 -I scripts/airgap/image_manifest.py load "$VERIFY_TMP/$_vtar.manifest" "$VERIFY_TMP/registry.raw" "$_vexpected") || _vrc=$?
    case "$_vrc" in
        0) ;;
        3) die "archive for $_vdst no longer matches its MANIFEST digest — do not trust this bundle" ;;
        4) die "registry image $_vdst is not a single-image manifest — a tag must resolve to exactly the packed image" ;;
        *) die "registry image $_vdst is not the packed image (config digest differs from the archive) — the tag was swapped or not overwritten; do not deploy it" ;;
    esac
    echo "==> verified $_vdst@$_vdigest"
}

load() {
    src=$1
    dst=$2
    key=$3
    ! left_out "$src" || return 0
    extra_args="${SKOPEO_ARGS:-}"
    if [ "${INSECURE_REGISTRY:-false}" = "true" ]; then
        extra_args="$extra_args --dest-tls-verify=false"
    fi
    echo "==> $src -> $dst"
    # shellcheck disable=SC2086
    run skopeo copy $extra_args "oci-archive:$ARTDIR/$src" "docker://$dst"
    verify_registry_image "$src" "$dst" "$key"
}

load qdrant-image.tar "$INTERNAL_REGISTRY/qdrant/qdrant:v1.19.2-unprivileged" qdrant_digest
# On the release path deploy renders OpenObserve by its verified digest (ADR-0006); the tag is a readable retag.
load openobserve-image.tar "$INTERNAL_REGISTRY/openobserve/openobserve:v1.2.0" openobserve_digest
load otelcol-image.tar "$INTERNAL_REGISTRY/otel/opentelemetry-collector-contrib:0.160.0" otelcol_digest
load "app-ingest-$IMAGE_SHA.tar" "$INTERNAL_REGISTRY/rosetta-ingest:$IMAGE_SHA" ingest_digest
load "app-agent-$IMAGE_SHA.tar" "$INTERNAL_REGISTRY/rosetta-agent:$IMAGE_SHA" agent_digest
# Optional images: the tags the chart's images.* values render.
if [ -n "$OPENWEBUI_TAR" ]; then
    load "$OPENWEBUI_TAR" "$INTERNAL_REGISTRY/rosetta-openwebui:v0.13.4-slim" openwebui_digest
fi
if [ -n "$OPENWEBUI_PROXY_TAR" ]; then
    load "$OPENWEBUI_PROXY_TAR" "$INTERNAL_REGISTRY/nginxinc/nginx-unprivileged:1.30.6-alpine" openwebui_proxy_digest
fi
if [ -n "$DECOMPILER_TAR" ]; then
    load "$DECOMPILER_TAR" "$(image_role_ref decompiler)" decompiler_digest
fi

echo ""
echo "Loaded $LOADED_COUNT images into $INTERNAL_REGISTRY (SHA tag: $IMAGE_SHA)."
[ "$LEFT_OUT_COUNT" = 0 ] || echo "$LEFT_OUT_COUNT more were there already, as signed:$LEFT_OUT"
next_step "sh scripts/tools/run-task.sh airgap:deploy"
