#!/bin/sh
# Optional smoke against the in-cluster agent; skips cleanly when nothing is
# ingested yet. Override the query with QUERY="...".

. "$(dirname -- "$0")/common.sh"

refuse_retired_keys
resolve_aliases
resolve_observability
require_env NAMESPACE
KC=${KC:-$(kc)}
resolve_trace_query
QUERY=${QUERY:-IEA500I operator message}
TRACE_TIMEOUT=${TRACE_TIMEOUT:-60}

if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    echo "[dryrun] $KC -n $NAMESPACE exec -i deploy/rag-agent -- python3 -c '... check /healthz ...'"
    echo "[dryrun] $KC -n $NAMESPACE exec -i deploy/rag-agent -- python3 - \"$QUERY\""
    if [ "$OTEL_TRACING_ENABLED" = "1" ]; then
        echo "[dryrun] $KC -n $NAMESPACE exec -i deploy/rag-agent -- python3 /app/scripts/trace_arrival.py --url ${TRACE_QUERY_URL:-<TRACE_QUERY_URL>} --operation v1.search --auth-stdin"
    else
        echo "[dryrun] tracing check skipped (OTEL_EXPORTER_OTLP_ENDPOINT=off)"
    fi
    exit 0
fi

_health_rc=0
$KC -n "$NAMESPACE" exec -i deploy/rag-agent -- python3 - <<'PYEOF' || _health_rc=$?
import os
import sys
from http.client import HTTPConnection, HTTPException
from socket import SOCK_STREAM, getaddrinfo
from urllib.parse import urlsplit

import httpx2

try:
    r = httpx2.get("http://localhost:8080/healthz", timeout=15)
    data = r.json()
    # The pod is ready without the embedder (WORD_SEARCH_FALLBACK_ENABLED) and without the reranker; a
    # deployment is not accepted so.
    if r.status_code != 200 or data.get("status") != "ok" or data.get("embed") is False or data.get("rerank") is False:
        print(f"healthz status={r.status_code} body={data}", file=sys.stderr)
        sys.exit(1)
    for name, state in (data.get("models") or {}).items():  # several models: a report, never a gate
        print(f"model {name}: {state}")
except Exception as e:
    print(f"healthz probe exception: {e}", file=sys.stderr)
    sys.exit(1)

# Without a key every Qdrant pod must answer 401: each pod is asked by its own address, because the
# Service picks one of them. A pod that does not answer is not open, but one at least must refuse.
url, refused = urlsplit(os.environ["QDRANT_URL"]), 0
try:
    pods = {found[4][0] for found in getaddrinfo(f"{url.hostname}-headless", url.port, type=SOCK_STREAM)}
except OSError:
    pods = set()
for pod in pods:
    try:
        ask = HTTPConnection(pod, url.port, timeout=10)
        ask.request("GET", "/collections")
        status = ask.getresponse().status
    except (OSError, HTTPException):
        continue
    if status != 401:
        print(f"a Qdrant pod answered HTTP {status} to a request without a key", file=sys.stderr)
        sys.exit(4)
    refused += 1
print(f"Qdrant without a key: refused by {refused} of {len(pods)} pods", file=sys.stdout if refused else sys.stderr)
if not refused:
    sys.exit(4)
# Before the first publish the agent is ready and refuses every search.
sys.exit(5 if data.get("representation") == "empty" else 0)
PYEOF
status=0
if [ "$_health_rc" -eq 5 ]; then
    status=3
elif [ "$_health_rc" -eq 4 ]; then
    die "E_QDRANT_OPEN: Qdrant is not proved to refuse a request that carries no key (see above). Any client that reaches it may read and change the corpus: docs/deploy.md#qdrant-operator-secret"
elif [ "$_health_rc" -ne 0 ]; then
    die "/healthz probe did not report ok — check the printed body: representation reembed_required/pending needs --reingest, legacy needs a new collection (unsupported stored data), unknown means the store is unreachable, otherwise Qdrant/embedder connectivity"
fi

# A signed statement of a user's groups counts for one minute. While readers are limited a clock that runs away would stop every
# answer, so Open WebUI, which signs, and each agent pod are compared long before that.
clock_of() {
    _now=$(date +%s)
    _there=$($KC -n "$NAMESPACE" exec "$@" -- date +%s </dev/null 2>/dev/null) || _there=""
    case $_there in ""|*[!0123456789]*) die "the clock of $1 cannot be read" ;; esac
    echo $((_there - _now))
}
if [ -n "${MANUAL_ACCESS_FILE:-}" ]; then
    _signer=$(clock_of deploy/rag-openwebui -c openwebui) || exit 1
    _pods=$($KC -n "$NAMESPACE" get pods -l app=rag-agent --field-selector=status.phase=Running -o name) || die "the agent pods cannot be listed"
    for _pod in $_pods; do
        _off=$(clock_of "$_pod" -c agent) || exit 1
        _off=$((_off - _signer))
        [ "${_off#-}" -le 20 ] ||
            die "E_CLOCKS: the clocks of Open WebUI and of $_pod are ${_off#-} seconds apart. Above 60 nobody's rights can be checked, and no question is answered: repair the time service of the two nodes"
    done
    echo "Clocks of Open WebUI and of the agent pods: at most 20 s apart"
fi

# Each z/OS connector of a systems file: a report, never a gate, as one that is down stops no other.
if [ -n "${ZOS_SYSTEMS_FILE:-}" ] && [ "$(bool_flag ZOS_READ_ENABLED false)" = "true" ]; then
    while read -r _connector _; do
        [ -n "$_connector" ] || continue
        _ready=$($KC -n "$NAMESPACE" get "deploy/$_connector" -o 'jsonpath={.status.readyReplicas}' </dev/null 2>/dev/null) || _ready=
        case $_ready in 1) _ready=ready ;; *) _ready="NOT ready (docs/deploy.md#zos-logon-stop)" ;; esac
        echo "z/OS connector $_connector: $_ready"
    done <<EOF
$(zos_connectors)
EOF
fi

# exit 3 from the pod = empty result = nothing ingested yet (skip, not fail).
[ "$status" -ne 0 ] || $KC -n "$NAMESPACE" exec -i deploy/rag-agent -- python3 - "$QUERY" <<'PYEOF' || status=$?
import httpx2
import sys

from rosetta.tools.signed import signed

url = "http://localhost:8080/v1/search"
content, headers = signed(url, {"query": sys.argv[1], "limit": 8})
r = httpx2.post(url, content=content, headers=headers, timeout=30)
r.raise_for_status()
hits = r.json()["hits"]
print(f"hits={len(hits)}")
sys.exit(0 if hits else 3)
PYEOF

if [ "$status" -eq 3 ]; then
    echo "SKIP: nothing ingested yet — run sh scripts/tools/run-task.sh airgap:ingest CORPUS_PVC=<pvc> first"
    if [ "$OTEL_TRACING_ENABLED" = "1" ]; then
        TRACING_LINE="Tracing:       SKIPPED (nothing ingested — no request traced yet)"
    else
        TRACING_LINE="Tracing:       OFF (disabled)"
    fi
    echo ""
    echo "================================================================================"
    echo "                  AIR-GAP PRODUCTION ACCEPTANCE REPORT"
    echo "================================================================================"
    echo "Namespace:       $NAMESPACE"
    echo "Agent /healthz:  OK (Qdrant, embedding, and representation gate operational)"
    echo "Smoke Search:    SKIPPED (Collection empty — nothing ingested yet)"
    echo "$TRACING_LINE"
    echo "Status:          INFRASTRUCTURE READY (Corpus not yet ingested)"
    echo "================================================================================"
    exit 0
elif [ "$status" -ne 0 ]; then
    die "search request failed (status $status)"
fi

# With tracing on, the search must land a v1.search span in OpenObserve (/healthz is green
# with a broken endpoint). Polled from the agent pod; credentials go on stdin, never argv.
run_trace_check() {
    printf '%s:%s\n' "$TRACE_QUERY_USER" "$TRACE_QUERY_PASSWORD" |
        $KC -n "$NAMESPACE" exec -i deploy/rag-agent -- python3 /app/scripts/trace_arrival.py \
            --url "$TRACE_QUERY_URL" --timeout "$TRACE_TIMEOUT" --operation v1.search --auth-stdin
}

if [ "$OTEL_TRACING_ENABLED" != "1" ]; then
    TRACING_LINE="Tracing:       OFF (disabled)"
else
    [ -n "${TRACE_QUERY_URL:-}" ] || die "tracing is enabled: TRACE_QUERY_URL is required"
    [ -n "${TRACE_QUERY_USER:-}" ] && [ -n "${TRACE_QUERY_PASSWORD:-}" ] ||
        die "tracing is enabled: TRACE_QUERY_USER and TRACE_QUERY_PASSWORD are required"
    if run_trace_check; then
        TRACING_LINE="Tracing:       OK (recent v1.search span in OpenObserve)"
    else
        die "no v1.search span landed in OpenObserve within ${TRACE_TIMEOUT}s — check OTEL_EXPORTER_OTLP_ENDPOINT and the OpenObserve deployment"
    fi
fi

echo "Smoke query returned hits. For an expected-substring check run:"
echo "  $KC -n $NAMESPACE exec deploy/rag-agent -- python3 /app/scripts/smoke_search.py --url http://localhost:8080 --query \"$QUERY\" --expect <substring>"

echo ""
echo "================================================================================"
echo "                  AIR-GAP PRODUCTION ACCEPTANCE REPORT"
echo "================================================================================"
echo "Namespace:       $NAMESPACE"
echo "Agent /healthz:  OK (Qdrant, embedding, and representation gate operational)"
echo "Smoke Search:    OK (Query: \"$QUERY\")"
echo "$TRACING_LINE"
echo "Status:          ACCEPTANCE CRITERIA PASSED"
echo "================================================================================"
