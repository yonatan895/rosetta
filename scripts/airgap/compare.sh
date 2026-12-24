# The comparisons that a change is judged by (docs/deploy.md#one-command, docs/deploy.md#drift-check).
# Sourced after common.sh, image_identity.sh and preflight.sh by apply.sh and drift.sh. They change nothing.
# They need resolve_deploy_inputs done and KC set. change_view.py does the comparing.

CHANGE_RECORD=rosetta-change-record

# Renders both charts from the settings into $1, and reads what Helm recorded for both releases.
compare_prepare() {
    CP_DIR=$1
    CP_INCOMPLETE=0
    rm -rf "$CP_DIR"
    mkdir -p "$CP_DIR"
    # deploy.sh renders the digests that this read-back of the registry gives, so a comparison needs it too.
    select_release_images
    # shellcheck disable=SC2086
    verify_registry_images $DEPLOY_IMAGES > "$CP_DIR/images.log"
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
    case "$_cr_state" in *", deployed") ;; *) CP_INCOMPLETE=1 ;; esac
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

# $@ = the parts, agent and qdrant when none is named; for compare_live too.
compare_changes() {
    CMP_FOUND=0
    [ $# -gt 0 ] || set -- agent qdrant
    for _cc_part in "$@"; do
        compare_run "$_cc_part: no change" python3 scripts/airgap/change_view.py changes \
            "$CP_DIR/$_cc_part-recorded.yaml" "$CP_DIR/$_cc_part-rendered.yaml"
    done
    unset _cc_part
}

compare_live() {
    CMP_FOUND=0
    [ $# -gt 0 ] || set -- agent qdrant
    for _cl_part in "$@"; do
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

# $1 = the data as JSON members. 1 when it cannot be written.
write_change_record() {
    { [ -n "$($KC -n "$NAMESPACE" get configmap "$CHANGE_RECORD" --ignore-not-found -o name 2>/dev/null)" ] ||
        $KC -n "$NAMESPACE" create configmap "$CHANGE_RECORD" >/dev/null 2>&1; } &&
        $KC -n "$NAMESPACE" patch configmap "$CHANGE_RECORD" --type merge -p "{\"data\":{$1}}" >/dev/null 2>&1
}

_settings_git() {
    LC_ALL=C env -u GIT_DIR -u GIT_WORK_TREE -u GIT_INDEX_FILE -u GIT_COMMON_DIR git -c core.fsmonitor= -C "$_si_dir" "$@"
}

# A key that the shell sets wins over the file, so it would be deployed and recorded under a revision that does
# not hold it. KC, SKOPEO_ARGS, the trust keys and the like are no settings and stay allowed.
refuse_shell_settings() {
    _rs_found=$(python3 -I -B scripts/airgap/config_tool.py settings-among "$_AIRGAP_ENV_CLI_KEYS") || exit 1
    [ -z "$_rs_found" ] ||
        die "E_SETTINGS_SHELL: the shell sets $_rs_found, which would win over the settings file and be in no settings revision. Nothing was changed. Run: unset $_rs_found. What is meant to stay belongs in the settings file"
    unset _rs_found
}

# Sets SETTINGS_ID, which names the exact settings: the commit that last changed the settings folder, or for a
# file outside git "file-" and its hash; then, when keys name other files, "+" and a hash of their content. SETTINGS_PROBLEM says why the settings cannot be named, else empty.
settings_identity() {
    SETTINGS_ID=""
    SETTINGS_PROBLEM=""
    [ -n "$_AIRGAP_ENV_FILE" ] || {
        SETTINGS_PROBLEM="there is no settings file: the settings come from the shell only"
        return 0
    }
    _si_files=$(export_operator_env; python3 -I -B scripts/airgap/config_tool.py named-files --env-file "$_AIRGAP_ENV_FILE") || {
        SETTINGS_PROBLEM="the files that the settings name could not be read"
        return 0
    }
    case $_AIRGAP_ENV_FILE in */*) _si_dir=${_AIRGAP_ENV_FILE%/*} ;; *) _si_dir=. ;; esac
    _si_dir=${_si_dir:-/}
    _si_base=${_AIRGAP_ENV_FILE##*/}
    _si_own=0
    if _si_top=$(_settings_git rev-parse --show-toplevel 2>&1); then
        [ "$(cd "$_si_top" && pwd -P)" != "$(cd "$REPO_ROOT" && pwd -P)" ] ||
            _settings_git ls-files --error-unmatch -- "$_si_base" >/dev/null 2>&1 || _si_own=1
    else
        case "$_si_top" in
            *"not a git repository"*) _si_own=1 ;;
            *) SETTINGS_PROBLEM="git cannot read the project that $_AIRGAP_ENV_FILE is in (run git -C $_si_dir status)"; return 0 ;;
        esac
    fi
    if [ "$_si_own" = 1 ]; then
        SETTINGS_ID=file-$(sha256sum < "$_AIRGAP_ENV_FILE" | cut -c1-40)${_si_files:++$_si_files}
        return 0
    fi
    if ! _settings_git ls-files --error-unmatch -- "$_si_base" >/dev/null 2>&1; then
        SETTINGS_PROBLEM="$_AIRGAP_ENV_FILE is not committed. git ignores *.env by default: put the line !*.env into .gitignore of the folder above it, then add and commit the file"
    elif ! _si_open=$(_settings_git status --porcelain -- . 2>/dev/null) || [ -n "$_si_open" ] ||
        ! _settings_git show "HEAD:./$_si_base" 2>/dev/null | cmp -s - "$_AIRGAP_ENV_FILE"; then
        SETTINGS_PROBLEM="the folder $_si_dir has changes that are not committed (git -C $_si_dir status)"
    elif [ ! -f "$_si_dir/release" ]; then
        SETTINGS_PROBLEM="$_si_dir/release is missing: one line, the release commit these settings are for (docs/deploy.md#settings-folder)"
    else
        SETTINGS_ID=$(_settings_git log -1 --format=%H -- . 2>/dev/null) || SETTINGS_ID=""
        [ -n "$SETTINGS_ID" ] || SETTINGS_PROBLEM="git names no commit for $_si_dir"
        SETTINGS_ID=$SETTINGS_ID${_si_files:++$_si_files}
    fi
    unset _si_top _si_open _si_own _si_base _si_files
}

# $1 = last-try or last-proof: that line of the record, empty when there is none.
read_change_record() {
    $KC -n "$NAMESPACE" get configmap "$CHANGE_RECORD" --ignore-not-found -o "jsonpath={.data.$1}" 2>/dev/null
}
