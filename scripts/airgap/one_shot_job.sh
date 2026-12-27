# Shared watcher for one-shot Jobs launched from the bastion (sourced by
# ingest.sh and generations.sh; needs common.sh, KC and NAMESPACE).
#
# watch_one_shot_job JOB TIMEOUT TASK MODE [UID]: waits for job/JOB, with quota fail-fast and
#   bounded removal of a refused Job. MODE follow streams pod logs (ingest); collect prints
#   the log once. Both end on the Job's Failed condition (retries spent or deadline
#   passed) and when the Job is gone (deleted from elsewhere) and its pods with it, not at TIMEOUT. UID is the Job the caller
#   created (from its create call); without it the uid is read by name. Returns 0 on
#   completion, exits non-zero otherwise: when the wait ends and the Job has not, mode
#   follow exits OSJ_STILL_OPEN_RC, any other end is 1. Cleanup never touches the cluster Job, except a
#   refused one, and that only by a delete conditional on its uid. The watch takes the caller's
#   exit trap: OSJ_AT_EXIT names a function to run at the exit instead.
#
# Stops are recorded before they are signalled (one_shot_stop_requested below). Known
# limit: a TERM sent to the whole process group reaches an observer's own just-started
# client at the same moment as the observer; that client can drop it before any record
# exists, and the observer's stop of it can be dropped too, so the launcher then waits
# for that client to end by itself.

# The exit code of a launcher that stopped waiting for a Job that may still run (the code
# of `timeout`): never a failed Job's.
OSJ_STILL_OPEN_RC=124

# The API path of job/$1 in NAMESPACE, for a delete with DeleteOptions.
job_api_path() {
    echo "/apis/batch/v1/namespaces/$NAMESPACE/jobs/$1"
}

# job_delete_options JOB UID: writes the DeleteOptions for a delete of job/JOB that the
# server refuses (Conflict) unless the Job of that name has uid UID, with foreground
# propagation (its pods go first), and prints the file's path. 1 for a uid that is not
# a Kubernetes uid. A delete by name alone could remove another run's Job of that name.
job_delete_options() {
    case "$2" in
        ""|*[!0123456789abcdef-]*) return 1 ;;
    esac
    printf '{"kind":"DeleteOptions","apiVersion":"v1","propagationPolicy":"Foreground","preconditions":{"uid":"%s"}}\n' \
        "$2" > "dist/$1-delete-options.json"
    echo "dist/$1-delete-options.json"
}

# One read of job/$1: JR_UID (empty when there is no Job of that name),
# JR_DELETING (its deletionTimestamp) and JR_CONDITIONS. 1 when unreadable.
read_job() {
    JR_UID=""
    JR_DELETING=""
    JR_CONDITIONS=""
    _rj=$($KC -n "$NAMESPACE" get job "$1" --ignore-not-found --request-timeout=30s \
        -o jsonpath='{.metadata.uid}{"|"}{.metadata.deletionTimestamp}{"|"}{range .status.conditions[*]}{.type}{"="}{.status}{","}{end}' 2>/dev/null) ||
        return 1
    [ -n "$_rj" ] || return 0
    IFS='|' read -r JR_UID JR_DELETING JR_CONDITIONS <<EOF
$_rj
EOF
    unset _rj
    [ -n "$JR_UID" ]
}

# For the pods of a Job: whether one still runs or stops, which can hold the work volume or the
# publish lock. pods_not_ended reads the answer to a question for OSJ_POD_STATES.
OSJ_POD_STATES='{range .items[*]}{.status.phase}{"|"}{.metadata.deletionTimestamp}{"\n"}{end}'
pods_not_ended() {
    grep -v -e '^$' -e '^Succeeded|$' -e '^Failed|$' | grep -q .
}

# Waits, 60 s at most, until no pod of the Job with uid $1 is left that has not ended. A pod
# outlives a Job that was deleted in the ordinary way by its grace period (30 s).
wait_for_pods_of_job() {
    _wp_look=0
    while [ "$_wp_look" -lt 12 ]; do
        if _wp_pods=$($KC -n "$NAMESPACE" get pods -l "batch.kubernetes.io/controller-uid=$1" --request-timeout=30s \
            -o jsonpath="$OSJ_POD_STATES" 2>/dev/null) && ! printf '%s\n' "$_wp_pods" | pods_not_ended; then
            break
        fi
        _wp_look=$((_wp_look + 1))
        sleep 5
    done
    unset _wp_look _wp_pods
}

# Sets JS_STATE to finished (absent, or Complete/Failed with no live or
# terminating pod, which could still hold the work volume or publish lock),
# unfinished or unreadable, and JS_UID to the uid of the Job that read judged
# (empty when absent). Never exits: the exit trap uses it.
job_state() {
    JS_UID=""
    JS_STATE=unreadable
    read_job "$1" || return 0
    _js_pods=$($KC -n "$NAMESPACE" get pods -l "job-name=$1" --request-timeout=30s \
        -o jsonpath="$OSJ_POD_STATES" 2>/dev/null) ||
        return 0
    JS_UID=$JR_UID
    JS_STATE=finished
    if [ -n "$JR_UID" ]; then
        case "$JR_CONDITIONS" in
            *Complete=True*|*Failed=True*) ;;
            *) JS_STATE=unfinished ;;
        esac
    fi
    if printf '%s\n' "$_js_pods" | pods_not_ended; then
        JS_STATE=unfinished
    fi
    unset _js_pods
}

# Sends one delete of job/$1 conditional on uid $2 (foreground): the server refuses it
# when the Job of that name has another uid. 0 when the request was accepted.
delete_job_by_uid() {
    _dj_opts=$(job_delete_options "$1" "$2") || return 1
    $KC delete --raw "$(job_api_path "$1")" -f "$_dj_opts" --request-timeout=30s >/dev/null 2>&1 || {
        unset _dj_opts
        return 1
    }
    unset _dj_opts
}

# After read_job: 0 when that Job no longer works on anything (none of that name, Complete,
# Failed, or already being deleted).
job_ended() {
    [ -n "$JR_UID" ] && [ -z "$JR_DELETING" ] || return 0
    case "$JR_CONDITIONS" in
        *Complete=True*|*Failed=True*) return 0 ;;
    esac
    return 1
}

# Reads FailedCreate quota messages (never echoed: they carry cluster figures). Prints the
# INGEST_* keys the refused resources map to, "other" for unsized ones, nothing if none.
one_shot_quota_keys() {
    awk '
        /forbidden: failed quota: / { print "other"; next }
        /exceeded quota/ {
            line = $0
            if (!sub(/.*requested: /, "", line)) { print "other"; next }
            sub(/, used: .*/, "", line)
            n = split(line, parts, ",")
            for (i = 1; i <= n; i++) {
                res = parts[i]
                sub(/=.*/, "", res)
                gsub(/[ \t]/, "", res)
                if (res == "requests.cpu" || res == "cpu") print "INGEST_CPU_REQUEST"
                else if (res == "requests.memory" || res == "memory") print "INGEST_MEMORY_REQUEST"
                else if (res == "limits.cpu") print "INGEST_CPU_LIMIT"
                else if (res == "limits.memory") print "INGEST_MEMORY_LIMIT"
                else print "other"
            }
        }' "$1" | LC_ALL=C sort -u
}

# Fixed operator message for a quota refusal: resource names and keys only,
# never figures from the cluster.
report_one_shot_quota_refusal() {
    # $1 marker file, $2 Job name, $3 rerun task
    _keys=""
    _what=""
    for _key in INGEST_CPU_REQUEST INGEST_MEMORY_REQUEST INGEST_CPU_LIMIT INGEST_MEMORY_LIMIT; do
        grep -qx "$_key" "$1" || continue
        case "$_key" in
            INGEST_CPU_REQUEST) _label="CPU requests" ;;
            INGEST_MEMORY_REQUEST) _label="memory requests" ;;
            INGEST_CPU_LIMIT) _label="CPU limits" ;;
            INGEST_MEMORY_LIMIT) _label="memory limits" ;;
        esac
        _keys="${_keys:+$_keys, }$_key"
        _what="${_what:+$_what, }$_label"
    done
    echo "::error::the namespace ResourceQuota refused the $2 Job's pod (FailedCreate: exceeded quota); the Job never started" >&2
    if [ -n "$_keys" ]; then
        echo "::error::refused on $_what: lower $_keys in airgap.env (docs/deploy.md, site sizing keys) or free that quota in namespace $NAMESPACE, then rerun $3" >&2
    fi
    if grep -qx other "$1"; then
        echo "::error::refused on a quota resource the INGEST_* sizing keys do not set: free that quota in namespace $NAMESPACE, then rerun $3" >&2
    fi
    unset _keys _what _key _label
}

# After a wait that ended without the Job's completion, sets OSJ_OUTCOME by one read of
# job/$1: complete (it ended as the wait gave up), open, unreadable, or failed (also when
# the Job is gone or another run's Job has its name). $2: the watched Job's uid, or empty.
one_shot_outcome() {
    OSJ_OUTCOME=unreadable
    read_job "$1" || return 0
    OSJ_OUTCOME=failed
    [ -n "$JR_UID" ] && [ -z "$JR_DELETING" ] || return 0
    [ -z "$2" ] || [ "$2" = "$JR_UID" ] || return 0
    case "$JR_CONDITIONS" in
        *Complete=True*) OSJ_OUTCOME=complete ;;
        *Failed=True*) ;;
        *) OSJ_OUTCOME=open ;;
    esac
}

# The operator's text when the wait ended and the Job did not: job/$1, waited $2 s of $3 s,
# mode $4. The Job is left as it is.
report_one_shot_still_open() {
    _what="has not finished"
    [ "$OSJ_OUTCOME" = open ] || _what="cannot be read, so whether it finished is not known"
    if [ "$4" = follow ]; then
        cat >&2 <<EOF
::error::stopped waiting: job/$1 in namespace $NAMESPACE $_what. This launcher waited $2 s (INGEST_TIMEOUT: $3 s) and did not stop the Job: it may still run, until its own deadline ($INGEST_JOB_DEADLINE_S s after it started), and may still complete.
    Do not start another ingest now. Watch this one: $KC -n $NAMESPACE logs -f job/$1
    Its state: $KC -n $NAMESPACE get job $1
    When it is Complete, go on with the step after the ingest. When it is Failed, read its log, then run the ingest again.
EOF
    else
        cat >&2 <<EOF
::error::stopped waiting: job/$1 in namespace $NAMESPACE $_what. This launcher waited $2 s (limit: $3 s). Unless a line below says that it was deleted, the Job may still run, until its own deadline ($INGEST_JOB_DEADLINE_S s after it started).
    Its state: $KC -n $NAMESPACE get job $1
    A new run is refused until it has ended.
EOF
    fi
    unset _what
}

# reap_owned_child PID: end a child this shell started and return only when
# it is gone. The caller ignores TERM and INT first. One `wait` is not
# enough: under bash a stop that arrived while an earlier stop was being
# handled makes the next `wait` return at once (status above 128) with the
# child still alive, and the child would outlive the launcher.
# 127 means the shell no longer has that child; the loop then ends.
reap_owned_child() {
    kill "$1" 2>/dev/null || true
    while kill -0 "$1" 2>/dev/null; do
        _reap_rc=0
        wait "$1" 2>/dev/null || _reap_rc=$?
        [ "$_reap_rc" -ne 127 ] || break
    done
    unset _reap_rc
}

# A child of a shell that traps TERM starts with that shell's handler, and a TERM
# taken before the child has reset it is dropped (dash nearly always when the kill
# follows the fork at once; bash seldom): a stop sent by signal alone can be lost.
# So the watch records its stop (OSJ_STOP_RECORD, this launcher's own) before it
# signals anything, and each child it may stop reads the record once its own
# handlers are in place, before anything that blocks. The record is written with
# `command :` and removed with `|| true`: a dist/ that cannot be written then costs
# only this protection, never the shell (a failed redirection on the special builtin
# `:` would end it) or the exit code (a failed removal under set -e would).
# Named only by one_shot_stop_init, never taken from the environment.
OSJ_STOP_RECORD=""
OSJ_AT_EXIT=:
one_shot_stop_requested() {
    [ -e "$OSJ_STOP_RECORD" ]
}

# one_shot_stop_init JOB: names this launcher's stop record for job/JOB and clears it.
# A launcher that runs the watch in a child calls it before the fork, so a stop it
# records while the child starts is never cleared by the child.
one_shot_stop_init() {
    OSJ_STOP_RECORD=dist/$1-stopping.$$
    rm -f "$OSJ_STOP_RECORD"
}

watch_one_shot_job() {
    _osj_job=$1
    _osj_timeout=$2
    _osj_task=$3
    _osj_mode=$4
    echo "==> Waiting for $_osj_job Job (timeout: ${_osj_timeout}s)..."
    _osj_started=$(date +%s)
    LOGS_PID=""
    WAIT_PID=""
    QUOTA_PID=""
    FAILED_PID=""
    cancelled=0
    # Quota fail-fast: a full ResourceQuota leaves the controller retrying FailedCreate until
    # the timeout. Scoped to the new Job's UID (the name is reused and old events outlive
    # their Job); off when the UID or events cannot be read (the wait alone decides).
    QUOTA_MARKER=dist/$_osj_job-quota-refused
    FAILED_MARKER=dist/$_osj_job-failed
    GONE_MARKER=dist/$_osj_job-gone
    rm -f "$QUOTA_MARKER" "$FAILED_MARKER" "$GONE_MARKER"
    [ -n "$OSJ_STOP_RECORD" ] || one_shot_stop_init "$_osj_job"
    OSJ_JOB_UID=${5:-}
    if [ -z "$OSJ_JOB_UID" ]; then
        OSJ_JOB_UID=$($KC -n "$NAMESPACE" get job "$_osj_job" -o jsonpath='{.metadata.uid}' 2>/dev/null) || OSJ_JOB_UID=""
    fi
    stop_job_observers() {
        trap '' TERM INT
        if [ -n "$WAIT_PID$LOGS_PID$QUOTA_PID$FAILED_PID" ]; then
            command : 2>/dev/null > "$OSJ_STOP_RECORD" || true
        fi
        for observer_pid in "$WAIT_PID" "$LOGS_PID" "$QUOTA_PID" "$FAILED_PID"; do
            [ -n "$observer_pid" ] || continue
            kill "$observer_pid" 2>/dev/null || true
        done
        for observer_pid in "$WAIT_PID" "$LOGS_PID" "$QUOTA_PID" "$FAILED_PID"; do
            [ -n "$observer_pid" ] || continue
            reap_owned_child "$observer_pid"
        done
        WAIT_PID=""
        LOGS_PID=""
        QUOTA_PID=""
        FAILED_PID=""
        rm -f "$OSJ_STOP_RECORD" 2>/dev/null || true
    }
    exit_if_cancelled() {
        # A stop recorded by the launcher that runs this watch in a child is its TERM.
        if [ "$cancelled" -eq 0 ] && one_shot_stop_requested; then
            cancelled=143
        fi
        [ "$cancelled" -ne 0 ] || return 0
        echo "::warning::observer cancelled; job/$_osj_job in namespace $NAMESPACE may still be running. Reconcile it explicitly before replacing the writer." >&2
        exit "$cancelled"
    }
    # Flag first, then check after assigning each $!: cancellation during
    # child setup must not lose ownership of a just-created process.
    # The handler also stops the observers: a trap between the last check and `wait`
    # would otherwise block until the Job wait ends, losing the operator's Ctrl-C.
    interrupt_job_observers() {
        command : 2>/dev/null > "$OSJ_STOP_RECORD" || true
        for observer_pid in "$WAIT_PID" "$LOGS_PID" "$QUOTA_PID" "$FAILED_PID"; do
            [ -n "$observer_pid" ] || continue
            kill "$observer_pid" 2>/dev/null || true
        done
    }
    trap 'cancelled=143; interrupt_job_observers' TERM
    trap 'cancelled=130; interrupt_job_observers' INT
    trap 'stop_job_observers; "$OSJ_AT_EXIT"' 0
    exit_if_cancelled
    # Follow each pod once, including a replacement after a Job retry. The
    # Job wait remains authoritative; this is only a log overlay. A short
    # Job (mode collect) is not followed: its log is printed once at the end.
    if [ "$_osj_mode" = follow ]; then
    (
        # A signal sets a flag rather than exiting between fork and assigning
        # $!: the exit handler can then always reap the owned stream.
        stopping=false
        stream_pid=""
        pod_rows_file=""
        # Same lost-wakeup guard as the parent: a stop that lands between a
        # check and `wait` also ends the blocking stream.
        trap 'stopping=true; if [ -n "$stream_pid" ]; then kill "$stream_pid" 2>/dev/null || true; fi' TERM INT
        trap 'trap "" TERM INT; if [ -n "$stream_pid" ]; then reap_owned_child "$stream_pid"; fi; if [ -n "$pod_rows_file" ]; then rm -f "$pod_rows_file"; fi' 0
        ! one_shot_stop_requested || exit 0
        pod_rows_file=$(mktemp)
        followed_pods=" "
        while [ "$stopping" = false ] && ! one_shot_stop_requested; do
            ( ! one_shot_stop_requested || exit 1
              exec $KC -n "$NAMESPACE" get pods -l "job-name=$_osj_job" \
                --sort-by=.metadata.creationTimestamp \
                -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.phase}{"\n"}{end}' ) > "$pod_rows_file" 2>/dev/null &
            stream_pid=$!
            [ "$stopping" = false ] || break
            wait "$stream_pid" || true
            [ "$stopping" = false ] || break
            stream_pid=""
            while read -r pod_name pod_phase; do
                [ "$stopping" = false ] || break
                [ -n "$pod_name" ] || continue
                case "$followed_pods" in *" $pod_name "*) continue ;; esac
                case "$pod_phase" in Running|Succeeded|Failed) ;; *) continue ;; esac
                ( ! one_shot_stop_requested || exit 1; exec $KC -n "$NAMESPACE" logs -f "$pod_name" ) 2>/dev/null &
                stream_pid=$!
                [ "$stopping" = false ] || break
                wait "$stream_pid" || true
                [ "$stopping" = false ] || break
                stream_pid=""
                followed_pods="$followed_pods$pod_name "
            done < "$pod_rows_file"
            [ "$stopping" = false ] || break
            ( ! one_shot_stop_requested || exit 1; exec sleep 2 ) &
            stream_pid=$!
            [ "$stopping" = false ] || break
            wait "$stream_pid" || true
            [ "$stopping" = false ] || break
            stream_pid=""
        done
    ) &
    LOGS_PID=$!
    exit_if_cancelled
    fi
    ( ! one_shot_stop_requested || exit 1
      exec $KC -n "$NAMESPACE" wait --for=condition=complete "job/$_osj_job" --timeout="${_osj_timeout}s" ) &
    WAIT_PID=$!
    exit_if_cancelled
    # A failed Job never becomes complete, so the wait above would run to the
    # timeout: the Failed condition (set only once the Job's retries are spent or
    # its deadline passed) ends it here, in both modes. A chained deploy
    # (ingest && deploy) is then skipped at once, not after INGEST_TIMEOUT.
    (
        stopping=false
        probe_pid=""
        trap 'stopping=true; if [ -n "$probe_pid" ]; then kill "$probe_pid" 2>/dev/null || true; fi' TERM INT
        trap 'trap "" TERM INT; if [ -n "$probe_pid" ]; then reap_owned_child "$probe_pid"; fi' 0
        ! one_shot_stop_requested || exit 0
        # A stopped probe exits 1: only the client's 0 means the Job failed.
        ( ! one_shot_stop_requested || exit 1
          exec $KC -n "$NAMESPACE" wait --for=condition=failed "job/$_osj_job" --timeout="${_osj_timeout}s" ) >/dev/null 2>&1 &
        probe_pid=$!
        [ "$stopping" = false ] || exit 0
        probe_result=0
        wait "$probe_pid" || probe_result=$?
        # A stop leaves probe_pid set and exits: the exit handler ignores
        # TERM and INT before it kills and reaps the probe. The parent
        # stops its observers twice (signal handler, then exit handler);
        # a reap here could be interrupted by the second stop and the
        # probe would outlive the launcher.
        [ "$stopping" = false ] || exit 0
        probe_pid=""
        if [ "$probe_result" -eq 0 ]; then
            : > "$FAILED_MARKER"
            kill "$WAIT_PID" 2>/dev/null || true
        fi
    ) &
    FAILED_PID=$!
    exit_if_cancelled
    if [ -n "$OSJ_JOB_UID" ]; then
        # Started after WAIT_PID so it can end the wait. It acts only while
        # the Job has never had a pod: a refusal that a later pod overtook
        # must not stop a running ingest. Marker first, then the kill, so the
        # parent can tell this stop from a genuine wait failure. It also ends the
        # wait for a Job that is gone: the client's wait does not notice a delete.
        (
            missing=0
            stopping=false
            probe_pid=""
            probe_file=""
            trap 'stopping=true; if [ -n "$probe_pid" ]; then kill "$probe_pid" 2>/dev/null || true; fi' TERM INT
            trap 'trap "" TERM INT; if [ -n "$probe_pid" ]; then reap_owned_child "$probe_pid"; fi; if [ -n "$probe_file" ]; then rm -f "$probe_file"; fi' 0
            ! one_shot_stop_requested || exit 0
            probe_file=$(mktemp)
            while [ "$stopping" = false ] && ! one_shot_stop_requested; do
                ( ! one_shot_stop_requested || exit 1
                  exec $KC -n "$NAMESPACE" get events \
                    --field-selector "involvedObject.uid=$OSJ_JOB_UID,reason=FailedCreate" \
                    -o jsonpath='{range .items[*]}{.message}{"\n"}{end}' ) > "$probe_file" 2>/dev/null &
                probe_pid=$!
                [ "$stopping" = false ] || break
                wait "$probe_pid" || : > "$probe_file"
                [ "$stopping" = false ] || break
                probe_pid=""
                refused=$(one_shot_quota_keys "$probe_file")
                if [ -n "$refused" ]; then
                    # "Never had a pod" needs both views: the Job's counters
                    # lag pod creation and finished pods, and a
                    # pod list misses pods already removed. Any read failure
                    # counts as "a pod may exist".
                    pods_seen=""
                    ( ! one_shot_stop_requested || exit 1
                      exec $KC -n "$NAMESPACE" get job "$_osj_job" \
                        -o jsonpath='{.status.active}{" "}{.status.succeeded}{" "}{.status.failed}{" "}{.status.uncountedTerminatedPods}' ) > "$probe_file" 2>/dev/null &
                    probe_pid=$!
                    [ "$stopping" = false ] || break
                    if wait "$probe_pid"; then
                        pods_seen=$(tr -d ' 0{}\n' < "$probe_file")
                    else
                        pods_seen=unknown
                    fi
                    [ "$stopping" = false ] || break
                    probe_pid=""
                    # The pod list is read last: it is the freshest view, so
                    # only a pod created between it and the kill can be missed.
                    if [ -z "$pods_seen" ]; then
                        ( ! one_shot_stop_requested || exit 1
                          exec $KC -n "$NAMESPACE" get pods -l "batch.kubernetes.io/controller-uid=$OSJ_JOB_UID" \
                            -o name ) > "$probe_file" 2>/dev/null &
                        probe_pid=$!
                        [ "$stopping" = false ] || break
                        if wait "$probe_pid"; then
                            pods_seen=$(tr -d ' \n' < "$probe_file")
                        else
                            pods_seen=unknown
                        fi
                        [ "$stopping" = false ] || break
                        probe_pid=""
                    fi
                    if [ -z "$pods_seen" ]; then
                        printf '%s\n' "$refused" > "$QUOTA_MARKER"
                        kill "$WAIT_PID" 2>/dev/null || true
                        break
                    fi
                fi
                # The Job is over when two looks in a row find neither it nor a pod of it that
                # has not ended: a pod outlives a deleted Job by its grace period and still
                # works on the data. A question that failed or was refused says nothing.
                ( ! one_shot_stop_requested || exit 1
                  exec $KC -n "$NAMESPACE" get job "$_osj_job" --ignore-not-found --request-timeout=30s \
                    -o jsonpath='{.metadata.uid}' ) > "$probe_file" 2>/dev/null &
                probe_pid=$!
                [ "$stopping" = false ] || break
                job_absent=false
                if wait "$probe_pid"; then
                    if [ -s "$probe_file" ]; then missing=0; else job_absent=true; fi
                fi
                [ "$stopping" = false ] || break
                probe_pid=""
                if [ "$job_absent" = true ]; then
                    ( ! one_shot_stop_requested || exit 1
                      exec $KC -n "$NAMESPACE" get pods -l "batch.kubernetes.io/controller-uid=$OSJ_JOB_UID" \
                        --request-timeout=30s -o jsonpath="$OSJ_POD_STATES" ) > "$probe_file" 2>/dev/null &
                    probe_pid=$!
                    [ "$stopping" = false ] || break
                    if wait "$probe_pid"; then
                        if pods_not_ended < "$probe_file"; then missing=0; else missing=$((missing + 1)); fi
                    fi
                    [ "$stopping" = false ] || break
                    probe_pid=""
                fi
                if [ "$missing" -ge 2 ]; then
                    : > "$GONE_MARKER"
                    kill "$WAIT_PID" 2>/dev/null || true
                    break
                fi
                ( ! one_shot_stop_requested || exit 1; exec sleep 5 ) &
                probe_pid=$!
                [ "$stopping" = false ] || break
                wait "$probe_pid" || true
                [ "$stopping" = false ] || break
                probe_pid=""
            done
        ) &
        QUOTA_PID=$!
        exit_if_cancelled
    fi
    wait_result=0
    wait "$WAIT_PID" || wait_result=$?
    exit_if_cancelled
    WAIT_PID=""
    stop_job_observers
    if [ "$wait_result" -ne 0 ] && [ -s "$QUOTA_MARKER" ]; then
        report_one_shot_quota_refusal "$QUOTA_MARKER" "$_osj_job" "$_osj_task"
        rm -f "$QUOTA_MARKER"
        # A refused Job left behind could start when quota frees and publish unwatched, so
        # it is removed (a pod created since goes with it; the run still fails), by a delete
        # conditional on the uid whose events showed the refusal: another Job of the same
        # name is never removed. The delete and the wait for it run in the background so a
        # trap can end them (stop_job_observers left TERM/INT ignored, so they are re-armed
        # here); --request-timeout and --timeout bound them.
        DELETE_PID=""
        interrupt_refused_job_delete() {
            trap '' TERM INT
            if [ -n "$DELETE_PID" ]; then
                reap_owned_child "$DELETE_PID"
            fi
            echo "::error::interrupted while removing the refused $_osj_job Job; delete it with: $KC -n $NAMESPACE delete job $_osj_job" >&2
            exit "$1"
        }
        trap 'interrupt_refused_job_delete 143' TERM
        trap 'interrupt_refused_job_delete 130' INT
        delete_result=1
        if _osj_opts=$(job_delete_options "$_osj_job" "$OSJ_JOB_UID"); then
            # A stop this client drops is bounded by its timeouts (up to 30 s).
            $KC delete --raw "$(job_api_path "$_osj_job")" -f "$_osj_opts" --request-timeout=30s >/dev/null 2>&1 &
            DELETE_PID=$!
            delete_result=0
            wait "$DELETE_PID" || delete_result=$?
            DELETE_PID=""
        fi
        if [ "$delete_result" -eq 0 ]; then
            # A stop this client drops is bounded by its timeouts (up to 300 s).
            $KC -n "$NAMESPACE" wait --for=delete "job/$_osj_job" --timeout=300s --request-timeout=30s >/dev/null 2>&1 &
            DELETE_PID=$!
            wait "$DELETE_PID" || delete_result=$?
        fi
        trap '' TERM INT
        DELETE_PID=""
        if [ "$delete_result" -eq 0 ]; then
            echo "::error::the refused $_osj_job Job was removed; rerun $_osj_task after lowering INGEST_* or freeing quota" >&2
        else
            echo "::error::could not remove the refused $_osj_job Job; delete it with: $KC -n $NAMESPACE delete job $_osj_job" >&2
        fi
        exit 1
    fi
    if [ "$wait_result" -ne 0 ] && [ -e "$GONE_MARKER" ]; then
        rm -f "$GONE_MARKER"
        echo "::error::job/$_osj_job in namespace $NAMESPACE was deleted before it finished, so this launcher stopped waiting; rerun $_osj_task" >&2
        exit 1
    fi
    OSJ_OUTCOME=failed
    if [ "$wait_result" -ne 0 ] && [ ! -e "$FAILED_MARKER" ]; then
        one_shot_outcome "$_osj_job" "$OSJ_JOB_UID"
        [ "$OSJ_OUTCOME" != complete ] || wait_result=0
    fi
    _osj_waited=$(($(date +%s) - _osj_started))
    rm -f "$FAILED_MARKER"
    if [ "$_osj_mode" = collect ]; then
        echo "==> Output of job/$_osj_job"
        $KC -n "$NAMESPACE" logs "job/$_osj_job" 2>/dev/null ||
            echo "::warning::job/$_osj_job has no readable log (no pod ran, or it was removed)" >&2
    fi
    if [ "$wait_result" -ne 0 ]; then
        [ "$OSJ_OUTCOME" != failed ] || echo "::error::$_osj_job Job did not complete successfully" >&2
        if [ "$_osj_mode" = follow ]; then
            $KC -n "$NAMESPACE" logs "job/$_osj_job" --tail=200 || true
        fi
        $KC -n "$NAMESPACE" get events --sort-by=.lastTimestamp | tail -30 || true
        # Last, below the log and the events: it says what to do.
        if [ "$OSJ_OUTCOME" != failed ]; then
            report_one_shot_still_open "$_osj_job" "$_osj_waited" "$_osj_timeout" "$_osj_mode"
            [ "$_osj_mode" != follow ] || exit "$OSJ_STILL_OPEN_RC"
        fi
        exit 1
    fi
    return 0
}
