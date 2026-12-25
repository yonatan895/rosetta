# One change at a time in a namespace (docs/deploy.md#change-lock). Sourced after common.sh and
# one_shot_job.sh by the commands that change what is served: deploy.sh, ingest.sh, retire_legacy.sh,
# pipeline.sh, apply.sh and generations.sh with --execute. They need KC and NAMESPACE.
#
# The lock is a ConfigMap, because its creation succeeds for one caller only, from whatever host.
# It names who holds it and is removed when the command ends; nothing removes another's lock. An
# ingest gives it back once job/ingest exists: from then on the unfinished Job itself refuses the others.
# A command started by a holder finds the lock's uid in ROSETTA_CHANGE_LOCK and shares it.

CHANGE_LOCK=rosetta-change-lock
CHANGE_LOCK_UID=""

# $1 = the command, as the refusal of another one names it.
take_change_lock() {
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    if [ -n "${ROSETTA_CHANGE_LOCK:-}" ]; then
        _cl_live=$($KC -n "$NAMESPACE" get configmap "$CHANGE_LOCK" --ignore-not-found -o 'jsonpath={.metadata.uid}' 2>/dev/null) || _cl_live=""
        [ "$_cl_live" = "$ROSETTA_CHANGE_LOCK" ] ||
            die "E_CHANGE_LOCK_LOST: the command that started $1 no longer holds ConfigMap $CHANGE_LOCK in namespace $NAMESPACE, so another change may be running. $1 changed nothing"
        unset _cl_live
        return 0
    fi
    _cl_who=$(printf '%s' "${USER:-${LOGNAME:-unknown}}" | LC_ALL=C tr -cd 'A-Za-z0-9._@-')
    _cl_host=$(uname -n)
    trap '' INT TERM HUP PIPE
    CHANGE_LOCK_UID=$($KC -n "$NAMESPACE" create configmap "$CHANGE_LOCK" --from-literal="command=$1" \
        --from-literal="who=$_cl_who" --from-literal="host=$_cl_host" --from-literal="pid=$$" \
        --from-literal="since=$(date -u +%Y-%m-%dT%H:%M:%SZ)" -o 'jsonpath={.metadata.uid}' 2>/dev/null) || CHANGE_LOCK_UID=""
    trap '_cl_rc=$?; release_change_lock; exit "$_cl_rc"' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP
    trap 'exit 141' PIPE
    [ -n "$CHANGE_LOCK_UID" ] || refuse_held_lock "$1"
    unset _cl_who _cl_host
    export ROSETTA_CHANGE_LOCK="$CHANGE_LOCK_UID"
    # These two look at job/ingest themselves; a disposal then still brings back an agent it had stopped.
    case "$1" in airgap:ingest|airgap:generations) ;; *) refuse_unfinished_ingest "$1" ;; esac
}

refuse_held_lock() {
    _cl_held=$($KC -n "$NAMESPACE" get configmap "$CHANGE_LOCK" --ignore-not-found \
        -o 'jsonpath={.data.command}{"|"}{.data.who}{"|"}{.data.host}{"|"}{.data.pid}{"|"}{.data.since}' 2>/dev/null) || _cl_held=""
    [ -n "$_cl_held" ] ||
        die "E_CHANGE_LOCK: cannot create ConfigMap $CHANGE_LOCK in namespace $NAMESPACE, which keeps two changes apart. $1 changed nothing. This login needs create, get and delete on configmaps there; if another command has just ended, run this one again"
    IFS='|' read -r _cl_what _cl_who _cl_on _cl_pid _cl_since <<EOF
$_cl_held
EOF
    if [ "$_cl_on" != "$_cl_host" ]; then
        _cl_say="Look on that host whether it still runs"
    elif [ -n "$_cl_pid" ] && [ -d "/proc/$_cl_pid" ]; then
        _cl_say="That process exists on this host: wait for it"
    else
        _cl_say="That process is gone from this host, so it was cut off before it could clean up"
    fi
    die "E_CHANGE_RUNNING: ${_cl_what:-another command} holds namespace $NAMESPACE since ${_cl_since:-an unknown time} (by ${_cl_who:-unknown} on ${_cl_on:-unknown}, process ${_cl_pid:-unknown}). $1 changed nothing. $_cl_say. Only when it no longer runs, remove its lock: $KC -n $NAMESPACE delete configmap $CHANGE_LOCK"
}

refuse_unfinished_ingest() {
    read_job ingest ||
        die "E_INGEST_UNREAD: cannot read job/ingest in namespace $NAMESPACE, so whether an ingest is running is not known. $1 changed nothing"
    job_ended ||
        die "E_INGEST_RUNNING: job/ingest in namespace $NAMESPACE has not finished. $1 changed nothing: it could restart Qdrant while the Job writes, or move the index under it. Wait until this shows Complete or Failed: $KC -n $NAMESPACE get job ingest. If the change cannot wait, stop the Job first and start it again afterwards: $KC -n $NAMESPACE delete job ingest"
}

# Only the lock this command took: the delete names its uid.
release_change_lock() {
    [ -n "$CHANGE_LOCK_UID" ] || return 0
    mkdir -p dist
    printf '{"kind":"DeleteOptions","apiVersion":"v1","preconditions":{"uid":"%s"}}\n' "$CHANGE_LOCK_UID" > dist/change-lock-delete-options.json
    $KC delete --raw "/api/v1/namespaces/$NAMESPACE/configmaps/$CHANGE_LOCK" -f dist/change-lock-delete-options.json >/dev/null 2>&1 ||
        echo "WARNING: this command has ended but could not remove its lock. If the lock still names process $$ of this host, remove it: $KC -n $NAMESPACE delete configmap $CHANGE_LOCK" >&2
    CHANGE_LOCK_UID=""
    unset ROSETTA_CHANGE_LOCK
}
