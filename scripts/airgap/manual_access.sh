#!/bin/sh
# Who may read which manuals: the site's file beside what the serving index and Open WebUI have
# (docs/deploy.md#manual-access-table). Read only; airgap:validate and airgap:deploy print the same table.
#
#   sh scripts/airgap/manual_access.sh           each label with its documents and groups
#   sh scripts/airgap/manual_access.sh LABEL     the documents of one label, by name

. "$(dirname -- "$0")/common.sh"

refuse_retired_keys
[ "$#" -le 1 ] || die "usage: sh scripts/airgap/manual_access.sh [LABEL]"
resolve_aliases
require_env NAMESPACE
[ -n "${MANUAL_ACCESS_FILE:-}" ] || die "MANUAL_ACCESS_FILE is not set: every user may read every document (docs/deploy.md#manual-access)"
KC=${KC:-$(kc)}
show_manual_access "$@"
