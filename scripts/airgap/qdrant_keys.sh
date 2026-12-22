#!/bin/sh
# The Qdrant key Secret <qdrant name>-apikey (api-key, read-only-api-key) when the operator owns it
# (QDRANT_OPERATOR_SECRET_ENABLED=true) and the chart renders none.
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
# replaces (the server refuses another one); empty for a new Secret. local.yaml is the chart form's
# copy of the keys: a rotation drops it, and the chart writes it again if it owns the Secret again.
new_key_secret() {
    python3 -I -B -c '
import base64, json, secrets, string, sys
name, version = sys.argv[1:]
def key():
    text = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(32))
    return base64.b64encode(text.encode()).decode()
secret = {"apiVersion": "v1", "kind": "Secret",
          "metadata": {"name": name, "annotations": {"helm.sh/resource-policy": "keep"}},
          "data": {"api-key": key(), "read-only-api-key": key()}}
if version:
    secret["metadata"]["resourceVersion"] = version
    secret["data"]["local.yaml"] = None
json.dump(secret, sys.stdout)' "$SECRET" "$1"
}

restart_order() {
    echo "==> Running pods still hold the keys they started with. In a maintenance window, in this order:"
    echo "    1. wait until no ingest or evaluation Job runs, and start none"
    echo "    2. $KC -n $NAMESPACE rollout restart statefulset/$QDRANT_NAME && $KC -n $NAMESPACE rollout status statefulset/$QDRANT_NAME --timeout=600s"
    echo "    3. $KC -n $NAMESPACE rollout restart deploy/rag-agent && $KC -n $NAMESPACE rollout status deploy/rag-agent --timeout=300s"
    echo "    4. sh scripts/tools/run-task.sh airgap:smoke"
    echo "    Searches fail from step 2 until step 3 ends."
}

STATE=$(qdrant_key_secret_state) ||
    die "E_QDRANT_KEYS_UNREADABLE: cannot read Secret $SECRET in namespace $NAMESPACE. Nothing was changed."
# The Secrets the live StatefulSet mounts; empty output when there is no StatefulSet.
_sts=$($KC -n "$NAMESPACE" get "statefulset/$QDRANT_NAME" --ignore-not-found \
    -o 'jsonpath=found{range .spec.template.spec.volumes[*]} {.secret.secretName}{end}' 2>/dev/null) ||
    die "E_QDRANT_KEYS_UNREADABLE: cannot read statefulset/$QDRANT_NAME in namespace $NAMESPACE. Nothing was changed."

if [ "$MODE" = "create" ]; then
    [ -z "$STATE" ] ||
        die "E_QDRANT_KEYS_EXIST: Secret $SECRET exists in namespace $NAMESPACE and is never overwritten. Keep it and its keys with adopt, or replace them with rotate. Nothing was changed."
    new_key_secret "" | $KC -n "$NAMESPACE" create -f - >/dev/null 2>&1 ||
        die "E_QDRANT_KEYS_WRITE: Secret $SECRET was not created: the namespace is missing, this identity may not create Secrets there, or the Secret appeared meanwhile. An existing Secret is never overwritten."
    echo "==> Created Secret $SECRET in namespace $NAMESPACE (two random keys, not shown)"
    [ -z "$_sts" ] || restart_order
    next_step "set QDRANT_OPERATOR_SECRET_ENABLED=true in airgap.env, then sh scripts/tools/run-task.sh airgap:validate"
    exit 0
fi

case "$STATE" in
    "") die "E_QDRANT_KEYS_ABSENT: there is no Secret $SECRET in namespace $NAMESPACE to $MODE. Nothing was changed." ;;
    "writer reader "*) ;;
    *) die "E_QDRANT_KEYS_INCOMPLETE: Secret $SECRET must hold non-empty api-key and read-only-api-key. Nothing was changed." ;;
esac
if [ "$MODE" = "adopt" ]; then
    $KC -n "$NAMESPACE" annotate secret "$SECRET" helm.sh/resource-policy=keep --overwrite >/dev/null 2>&1 ||
        die "E_QDRANT_KEYS_WRITE: Secret $SECRET could not be annotated; its keys are unchanged"
    echo "==> Secret $SECRET keeps its keys and stays when the chart stops rendering it"
    next_step "set QDRANT_OPERATOR_SECRET_ENABLED=true in airgap.env, then sh scripts/tools/run-task.sh airgap:validate and airgap:deploy (Qdrant restarts once, with the same keys)"
    exit 0
fi
case " $_sts " in
    *" $SECRET "*) die "E_QDRANT_KEYS_CHART_OWNED: statefulset/$QDRANT_NAME still runs in the chart's own key form, where a rotation deletes the Secret and deploys again (docs/deploy.md, Qdrant key rotation). Nothing was changed." ;;
esac
new_key_secret "${STATE##* }" | $KC -n "$NAMESPACE" patch secret "$SECRET" --type=merge --patch-file=/dev/stdin >/dev/null 2>&1 ||
    die "E_QDRANT_KEYS_WRITE: Secret $SECRET was not rotated: this identity may not patch it, or it changed meanwhile. Read it again by running the same command."
echo "==> Rotated both keys of Secret $SECRET in namespace $NAMESPACE (not shown)"
restart_order
