# The comparisons that a change is judged by (docs/deploy.md#one-command, docs/deploy.md#drift-check).
# Sourced after common.sh, image_identity.sh and preflight.sh by apply.sh and drift.sh. They change nothing.
# They need resolve_deploy_inputs done and KC set. change_view.py does the comparing.

CHANGE_RECORD=rosetta-change-record

# Renders both charts from the settings into $1, and reads what Helm recorded for both releases.
compare_prepare() {
    CP_DIR=$1
    rm -rf "$CP_DIR"
    mkdir -p "$CP_DIR"
    if [ "$OPENWEBUI_ENABLED" = "true" ]; then
        ROUTE_DESTINATION_CA_FILE=$CP_DIR/namespace-service-ca.crt
        fetch_route_destination_ca "$ROUTE_DESTINATION_CA_FILE"
    fi
    # In a subshell that stops at its first error: an `||` after it would switch that off.
    set +e
    (set -e; preflight_render "$CP_DIR"; with_qdrant_overrides release render_qdrant_release "$CP_DIR") > "$CP_DIR/render.log" 2>&1
    _cp_rc=$?
    set -e
    [ "$_cp_rc" -eq 0 ] || {
        grep '^FAIL' "$CP_DIR/render.log" >&2 || tail -n 5 "$CP_DIR/render.log" >&2
        die "the charts could not be rendered from these settings; nothing was compared"
    }
    compare_read_record mainframe-rag agent
    compare_read_record "$QDRANT_RELEASE" qdrant
    unset _cp_rc
}

# $1 = the Helm release, $2 = the file name part. No Secret value reaches the file.
compare_read_record() {
    _cr_known=$(recorded_release "$1") || die "cannot read Helm's records in namespace $NAMESPACE; nothing was compared"
    : > "$CP_DIR/$2-recorded.yaml"
    if [ -z "$_cr_known" ]; then
        echo "==> Helm release $1: not deployed yet"
        return 0
    fi
    _cr_text=$(helm get metadata "$1" --namespace "$NAMESPACE" -o json) &&
        _cr_state=$(printf '%s\n' "$_cr_text" | python3 scripts/airgap/change_view.py revision) &&
        _cr_text=$(helm get manifest "$1" --namespace "$NAMESPACE") ||
        die "cannot read Helm's record of release $1; nothing was compared"
    printf '%s\n' "$_cr_text" | python3 scripts/airgap/change_view.py redact > "$CP_DIR/$2-recorded.yaml" ||
        die "cannot read Helm's record of release $1; nothing was compared"
    echo "==> Helm release $1: $_cr_state"
    unset _cr_known _cr_text _cr_state
}

# Runs one comparison: sets CMP_FOUND to 1 when it printed differences, prints $1 when there are none.
compare_run() {
    _cr_none=$1
    shift
    _cr_rc=0
    "$@" || _cr_rc=$?
    case "$_cr_rc" in
        0) echo "    $_cr_none" ;;
        3) CMP_FOUND=1 ;;
        *) die "the comparison could not be made; see the line above" ;;
    esac
    unset _cr_none _cr_rc
}

compare_changes() {
    CMP_FOUND=0
    for _cc_part in agent qdrant; do
        compare_run "$_cc_part: no change" python3 scripts/airgap/change_view.py changes \
            "$CP_DIR/$_cc_part-recorded.yaml" "$CP_DIR/$_cc_part-rendered.yaml"
    done
    unset _cc_part
}

compare_live() {
    CMP_FOUND=0
    for _cl_part in agent qdrant; do
        python3 scripts/airgap/change_view.py objects "$CP_DIR/$_cl_part-recorded.yaml" > "$CP_DIR/$_cl_part-objects.yaml" ||
            die "Helm's record could not be read; nothing was compared"
        [ -s "$CP_DIR/$_cl_part-objects.yaml" ] || continue
        $KC -n "$NAMESPACE" get -f "$CP_DIR/$_cl_part-objects.yaml" --ignore-not-found -o json > "$CP_DIR/$_cl_part-live.json" ||
            die "cannot read the live objects of namespace $NAMESPACE; nothing was compared"
        compare_run "$_cl_part: every declared field is as recorded" python3 scripts/airgap/change_view.py declared \
            "$CP_DIR/$_cl_part-recorded.yaml" < "$CP_DIR/$_cl_part-live.json"
    done
    unset _cl_part
}

# What the API server says to the new objects, without storing them. Not a verdict: this request merges the
# way the client does, and Helm merges from its record, so a refusal here can be wrong about one field.
compare_accepted() {
    for _ca_part in agent qdrant; do
        python3 scripts/airgap/change_view.py objects "$CP_DIR/$_ca_part-rendered.yaml" > "$CP_DIR/$_ca_part-new.yaml" ||
            die "the render could not be read; nothing was compared"
        if $KC -n "$NAMESPACE" apply --dry-run=server -f "$CP_DIR/$_ca_part-new.yaml" > "$CP_DIR/$_ca_part-dry-run.log" 2>&1; then
            echo "    $_ca_part: the cluster accepts every object (dry run)"
        else
            echo "    $_ca_part: the cluster refused at least one object (dry run). Read this before you go on:"
            grep -v -i -e '^Warning' -e '(server dry run)$' "$CP_DIR/$_ca_part-dry-run.log" | cut -c1-400 | head -n 10 | sed 's/^/      /' || true
        fi
    done
    unset _ca_part
}

# $1 = last-try or last-proof: that line of the record, empty when there is none.
read_change_record() {
    $KC -n "$NAMESPACE" get configmap "$CHANGE_RECORD" --ignore-not-found -o "jsonpath={.data.$1}" 2>/dev/null
}
