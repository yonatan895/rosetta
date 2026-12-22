#!/bin/sh
# Published-bundle Helm lifecycle rehearsal. Run from the verified source checkout;
# common.sh remains the operator-file/explicit-environment precedence owner.
set -eu
set -a
. "$(dirname -- "$0")/../airgap/common.sh"
resolve_aliases
resolve_observability
set +a

DATA_NS="$NAMESPACE"
B_MARKER=chart-lifecycle-B
export DATA_NS B_MARKER
PULL_SECRET_SRC=${PULL_SECRET:-}
export PULL_SECRET_SRC
# Open WebUI is default-on (ADR-0008) and needs an IdP this Kind lane lacks: opt out.
OPENWEBUI_ENABLED=${OPENWEBUI_ENABLED:-false}
export OPENWEBUI_ENABLED
mkdir -p dist
# Seconds, so first: every object the charts can render, with every option on, put to this API server.
python3 scripts/ci/chart_options.py admit "$NAMESPACE-options"
# The installed release must never own the explicit ingest Job.
OTEL_DEPLOYMENT_ENVIRONMENT=chart-lifecycle-A python3 scripts/airgap/map_values.py \
    --without-ingest-job --out dist/chart-lifecycle-a.yaml
OTEL_DEPLOYMENT_ENVIRONMENT="$B_MARKER" python3 scripts/airgap/map_values.py \
    --without-ingest-job --out dist/chart-lifecycle-b.yaml
# The deployed release's rag-qdrant-ingress admits its own namespace only, and the rehearsal's agent
# runs in another one. Policies are additive: this one admits that agent while the rehearsal runs.
trap 'kubectl -n "$DATA_NS" delete networkpolicy chart-lifecycle-qdrant --ignore-not-found' EXIT
kubectl -n "$DATA_NS" apply -f - <<EOF
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata: {name: chart-lifecycle-qdrant}
spec:
  podSelector: {matchLabels: {app.kubernetes.io/name: qdrant}}
  policyTypes: [Ingress]
  ingress:
    - from:
        - namespaceSelector: {matchLabels: {kubernetes.io/metadata.name: "$DATA_NS-chart"}}
          podSelector: {matchLabels: {app: rag-agent}}
      ports: [{protocol: TCP, port: 6333}]
EOF
sh scripts/ci/chart_lifecycle.sh "$NAMESPACE-chart" charts/rosetta \
    dist/chart-lifecycle-a.yaml dist/chart-lifecycle-b.yaml
