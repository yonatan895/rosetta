#!/bin/sh
# The Qdrant key Secret <qdrant name>-apikey (api-key, read-only-api-key) when the operator owns it
# (QDRANT_OPERATOR_SECRET_ENABLED=true) and the chart renders none.
#
# The Secret always serves both forms of Qdrant pod: the operator's form reads the two keys, the
# chart's form reads only local.yaml, and starts WITHOUT authentication when that is missing. So
# every write here holds all three, and no restart of any pod at any moment starts Qdrant open.
#
#   sh scripts/airgap/qdrant_keys.sh create                       two random keys; refuses an existing Secret
#   sh scripts/airgap/qdrant_keys.sh adopt                        keep the chart's Secret and its keys, unchanged
#   sh scripts/airgap/qdrant_keys.sh rotate --confirm <secret>    two new keys, then the printed restart order
#
# Key values are never printed and never on a command line; the client's own text is not shown.
# Runbook: docs/deploy.md#qdrant-operator-secret

. "$(dirname -- "$0")/common.sh"

refuse_retired_keys
usage="usage: $0 create | adopt | rotate --confirm <secret name>"
MODE=${1:-}
CONFIRM=""
case "$MODE $#" in
    "create 1"|"adopt 1") ;;
    "rotate 3") [ "$2" = "--confirm" ] || die "E_QDRANT_KEYS_ARGS: $usage"; CONFIRM=$3 ;;
    *) die "E_QDRANT_KEYS_ARGS: $usage" ;;
esac

resolve_aliases
check_value_syntax QDRANT_RELEASE '[a-z0-9]([-a-z0-9]*[a-z0-9])?' "a DNS-1123 label (lowercase alphanumerics, '-')"
QDRANT_NAME=$(qdrant_fullname)
SECRET=$QDRANT_NAME-apikey
[ "$MODE" != "rotate" ] || [ "$CONFIRM" = "$SECRET" ] ||
    die "E_QDRANT_KEYS_CONFIRM: rotate replaces both keys and needs a maintenance window; run it with --confirm $SECRET"

if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    echo "[dryrun] $MODE Secret $SECRET in namespace $NAMESPACE: no cluster read or change"
    exit 0
fi
MANIFEST=$(find_manifest)
check_checkout_sha
check_gap_release_stage "$MANIFEST"
require_kc
KC=${KC:-$(kc)}

# The Secret as JSON on stdout, for the client's stdin only. $1 = the resourceVersion a rotation
# replaces (the server refuses another one); empty for a new Secret. local.yaml is byte for byte what
# the chart writes for these keys (its qdrant.secret template), so a chart that owns the Secret again
# finds nothing to change.
new_key_secret() {
    python3 -I -B -c '
import base64, json, secrets, string, sys
name, version = sys.argv[1:]
def key():
    return "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(32))
writer, reader = key(), key()
data = {"api-key": writer, "read-only-api-key": reader,
        "local.yaml": f"service:\n  api_key: {writer}\n  read_only_api_key: {reader}"}
secret = {"apiVersion": "v1", "kind": "Secret",
          "metadata": {"name": name, "annotations": {"helm.sh/resource-policy": "keep"}},
          "data": {name: base64.b64encode(text.encode()).decode() for name, text in data.items()}}
if version:
    secret["metadata"]["resourceVersion"] = version
json.dump(secret, sys.stdout)' "$SECRET" "$1"
}

restart_order() {
    echo "==> Pods that already run hold the keys they started with. If Qdrant runs here, in a maintenance window, in this order:"
    echo "    1. wait until no ingest or evaluation Job runs, and start none"
    echo "    2. $KC -n $NAMESPACE rollout restart statefulset/$QDRANT_NAME && $KC -n $NAMESPACE rollout status statefulset/$QDRANT_NAME --timeout=600s"
    echo "    3. $KC -n $NAMESPACE rollout restart deploy/rag-agent && $KC -n $NAMESPACE rollout status deploy/rag-agent --timeout=300s"
    echo "    4. sh scripts/tools/run-task.sh airgap:smoke"
    echo "    Searches fail from step 2 until step 3 ends."
}

STATE=$(qdrant_key_secret_state) ||
    die "E_QDRANT_KEYS_UNREADABLE: cannot read Secret $SECRET in namespace $NAMESPACE. Nothing was changed."

if [ "$MODE" = "create" ]; then
    [ -z "$STATE" ] ||
        die "E_QDRANT_KEYS_EXIST: Secret $SECRET exists in namespace $NAMESPACE and is never overwritten. Keep it and its keys with adopt, or replace them with rotate. Nothing was changed."
    new_key_secret "" | $KC -n "$NAMESPACE" create -f - >/dev/null 2>&1 ||
        die "E_QDRANT_KEYS_WRITE: Secret $SECRET was not created: the namespace is missing, this identity may not create Secrets there, or the Secret appeared meanwhile. An existing Secret is never overwritten."
    echo "==> Created Secret $SECRET in namespace $NAMESPACE (two random keys, not shown)"
    restart_order
    next_step "set QDRANT_OPERATOR_SECRET_ENABLED=true in airgap.env, then sh scripts/tools/run-task.sh airgap:validate and airgap:deploy"
    exit 0
fi

[ -n "$STATE" ] || die "E_QDRANT_KEYS_ABSENT: there is no Secret $SECRET in namespace $NAMESPACE to $MODE. Nothing was changed."
if [ "$MODE" = "adopt" ]; then
    case "$STATE" in
        "whole "*) ;;
        *) die "E_QDRANT_KEYS_INCOMPLETE: Secret $SECRET must hold non-empty api-key, read-only-api-key and local.yaml. Nothing was changed. rotate writes all three with new keys." ;;
    esac
    $KC -n "$NAMESPACE" annotate secret "$SECRET" helm.sh/resource-policy=keep --overwrite >/dev/null 2>&1 ||
        die "E_QDRANT_KEYS_WRITE: Secret $SECRET could not be annotated; its keys are unchanged"
    echo "==> Secret $SECRET keeps its keys and stays when the chart stops rendering it"
    next_step "set QDRANT_OPERATOR_SECRET_ENABLED=true in airgap.env, then sh scripts/tools/run-task.sh airgap:validate and airgap:deploy (Qdrant restarts once, with the same keys)"
    exit 0
fi
new_key_secret "${STATE##* }" | $KC -n "$NAMESPACE" patch secret "$SECRET" --type=merge --patch-file=/dev/stdin >/dev/null 2>&1 ||
    die "E_QDRANT_KEYS_WRITE: Secret $SECRET was not rotated: this identity may not patch it, or it changed meanwhile. Read it again by running the same command."
echo "==> Rotated both keys of Secret $SECRET in namespace $NAMESPACE (not shown)"
restart_order
