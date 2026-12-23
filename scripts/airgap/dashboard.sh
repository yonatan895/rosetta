#!/bin/sh
# Load the release's OpenObserve dashboard by hand, as airgap:deploy does after its rollout
# (docs/observability.md#model-performance-dashboard):
#
#   sh scripts/airgap/dashboard.sh
#
# Safe to repeat: the dashboard of that title is replaced in place. It needs the bundled
# OpenObserve, read access to Secret openobserve-credentials and exec on the agent pods.

. "$(dirname -- "$0")/common.sh"

refuse_retired_keys
[ "$#" -eq 0 ] || die "usage: sh scripts/airgap/dashboard.sh (no arguments)"
resolve_aliases
resolve_observability
require_env NAMESPACE
[ "$OTEL_BUNDLED" = "1" ] || die "no bundled OpenObserve to load the dashboard into (tracing off or external OTLP endpoint)"
KC=${KC:-$(kc)}

if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    echo "[dryrun] $KC -n $NAMESPACE exec -i deploy/rag-agent -c agent -- python3 -I /app/scripts/load_dashboard.py --url http://openobserve:5080 --auth-stdin"
    exit 0
fi
DASHBOARD_LINE=$(load_dashboard) || die "the OpenObserve dashboard was not loaded: $DASHBOARD_LINE"
echo "==> $DASHBOARD_LINE"
