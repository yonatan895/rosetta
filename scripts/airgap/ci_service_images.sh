#!/bin/sh
# AIR-GAP SIDE, on the bastion after airgap:load: put the two service images of the GitLab jobs
# (Qdrant and OpenObserve) under the registry path the CI pulls from, and print what to set in GitLab.
#
#   sh scripts/airgap/ci_service_images.sh <registry>/<path>
#
# <registry>/<path> is where the CI pulls from, as the GitLab project variable for it says
# (docs/deploy.md, Quay image roles). When it is INTERNAL_REGISTRY itself nothing is copied. Each image is checked against the packed MANIFEST where it is read and where it is
# written, so what a job runs is what the bundle brought. A rerun changes nothing.
# Registry credentials as for load.sh; the login must be able to write to the CI path.

. "$(dirname -- "$0")/common.sh"
. "$(dirname -- "$0")/image_identity.sh"

enforce_product_rules
resolve_aliases
require_env INTERNAL_REGISTRY
CI_PATH=${1:-}
case "$CI_PATH" in
    "") die "usage: sh scripts/airgap/ci_service_images.sh <registry>/<path> (where the CI pulls from: GitLab's registry project variable)" ;;
    *://*|*/|*@*|*[[:space:]]*) die "the CI registry path must be <registry>/<path>: no https://, no slash at the end, no digest" ;;
esac
command -v skopeo >/dev/null 2>&1 || die "skopeo is required on the air-gap bastion"
MANIFEST=$(find_manifest)
[ -n "$MANIFEST" ] || die "packed MANIFEST.txt not found: run this in the release's clone on the bastion, after airgap:load"
QDRANT_IMAGE_TAG=$(sed -n 's/^docker\.io\/qdrant\/qdrant:\(v[0-9.]*\)-unprivileged .*/\1/p' images.txt)

SOURCE_REGISTRY=$INTERNAL_REGISTRY
# The copy reads and writes through the site registry: load.sh's options hold for both ends.
_both=$(inspect_args)
SRC_ARGS=$(printf '%s' "$_both" | sed 's/ --/ --src-/g')
DEST_ARGS=$(printf '%s' "$_both" | sed 's/ --/ --dest-/g')
SETTINGS=""

for role in qdrant openobserve; do
    INTERNAL_REGISTRY=$SOURCE_REGISTRY
    source_ref=$(image_role_ref "$role")
    verify_registry_role "$role"
    INTERNAL_REGISTRY=$CI_PATH
    ref=$(image_role_ref "$role")
    if [ "$ref" != "$source_ref" ]; then
        echo "==> $source_ref -> $ref"
        # shellcheck disable=SC2086
        run skopeo copy $SRC_ARGS $DEST_ARGS "docker://$source_ref" "docker://$ref"
        [ "${AIRGAP_DRYRUN:-0}" = 1 ] || verify_registry_role "$role"
    fi
    upper=$(printf '%s' "$role" | tr 'a-z' 'A-Z')
    eval "digest=\$IMAGE_DIGEST_$upper"
    if grep -Eq "^  CI_${upper}_IMAGE: \"[^\"]*@$digest\"\$" .gitlab-ci.yml; then
        SETTINGS="$SETTINGS
  CI_${upper}_IMAGE: leave it unset (delete it if it is set); .gitlab-ci.yml already names this image"
    else
        SETTINGS="$SETTINGS
  CI_${upper}_IMAGE=${ref%:*}@$digest"
    fi
done

echo ""
echo "GitLab, Settings > CI/CD > Variables (not protected, not masked):$SETTINGS"
