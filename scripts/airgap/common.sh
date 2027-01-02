#!/bin/sh
# Shared plumbing sourced by scripts/airgap/*.sh (POSIX sh, set -eu): loads the
# operator env file, resolves defaults and fails closed on the product's hard rules.

set -eu

REPO_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
cd "$REPO_ROOT"

# Explicit (non-empty) environment beats the env file: snapshot operator keys,
# read the file, restore. Empty counts as unset, matching ${VAR:-default}.
OPERATOR_ENV_KEYS="
AGENT_CPU_LIMIT
AGENT_CPU_REQUEST
AGENT_MEMORY_LIMIT
AGENT_MEMORY_REQUEST
AGENT_NETWORK_POLICY
AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES
AIRGAP_APP_REGISTRY
AIRGAP_BUNDLE_DIR
AIRGAP_DRYRUN
AIRGAP_ENV
AIRGAP_TASK_ARCHIVE
AIRGAP_WORKSPACE
ANSWER_CODING_MODE_ENABLED
ANSWER_CURRENCY_LINE_ENABLED
ANSWER_DOCUMENT_FRONT_CHUNKS
ANSWER_EXCERPT_NUMBERS_ENABLED
ANSWER_EXPAND_BUDGET
ANSWER_EXPAND_ENABLED
ANSWER_EXPAND_PER_HIT
ANSWER_HIT_LIMIT
ANSWER_NEAR_TOKENS
ANSWER_NOT_FILED_ENABLED
ANSWER_OBSERVATION_EVIDENCE_ENABLED
ANSWER_SCRIPT_CHECK_ENABLED
ANSWER_SCRIPT_PLACES_ENABLED
ANSWER_SELECT_BY_NEED_ENABLED
ANSWER_SELECT_CANDIDATES
ANSWER_SELECT_ENABLED
ANSWER_SELECT_EXCERPT_CHARS
ANSWER_SELECT_IDENTIFIERS_ENABLED
ANSWER_SELECT_TIMEOUT_S
ANSWER_SPL_MODE_ENABLED
ANSWER_WINDOW_BUDGET
ANSWER_WINDOW_ENABLED
ANSWER_WINDOW_HITS
ANSWER_WINDOW_PER_SIDE
CALLER_MODEL_KEYS_ENABLED
CHAT_COMPACT_AT_TOKENS
CHAT_FOLLOWUP_ANCHOR_ENABLED
CHAT_FOLLOWUP_TOPIC_ENABLED
CHAT_IMAGES_ENABLED
CHAT_IMAGE_MAX_BYTES
CHAT_IMAGE_MAX_COUNT
CHAT_IMAGE_MAX_PIXELS
CHAT_MAX_PRIOR_TURN_CHARS
CHAT_MAX_TURNS
CHAT_STREAM_PROGRESS_ENABLED
CONTEXTUAL_EMBED_ENABLED
CONTEXT_LLM_BASE_URL
CONTEXT_LLM_MODEL
CORPUS_PVC
DECOMPILER_CPU_LIMIT
DECOMPILER_CPU_REQUEST
DECOMPILER_ENABLED
DECOMPILER_MEMORY_LIMIT
DECOMPILER_MEMORY_REQUEST
DECOMPILER_PROFILE
DECOMPILER_SECRET
DENSE_DIM
DENSE_HNSW_EF
DENSE_QUANTIZATION
DENSE_QUANT_OVERSAMPLING
DENSE_QUANT_RESCORE
DENSE_QUERY_INSTRUCTION
DEPARTMENT_KEY_GROUPS
EMBED_BASE_URL
EMBED_MAX_INPUT_CHARS
EMBED_MODE
EMBED_MODEL
EMBED_MODEL_REVISION
EMBED_REQUEST_MAX_CHARS
EMBED_REQUEST_MAX_INPUTS
EMBED_REQUEST_STREAMS
EMBED_TIMEOUT_S
FEEDBACK_ENABLED
FEEDBACK_LIVE_AND_FAILED_ENABLED
FEEDBACK_REPLAY_ENABLED
FEEDBACK_RETENTION_DAYS
FEEDBACK_SECRET
FEEDBACK_STORAGE_SIZE
GATEWAY_API_KEY_SECRET
GATEWAY_API_KEY_SECRET_KEY
GATEWAY_BASE_URL
GATEWAY_CA_CONFIGMAP
GATEWAY_PROBE_MAX_TOKENS
GHCR_OWNER
GITLAB_GATEWAY_CA_FILE
GITLAB_GATEWAY_CONFIG_FILE
GITLAB_GATEWAY_CPU_LIMIT
GITLAB_GATEWAY_CPU_REQUEST
GITLAB_GATEWAY_EGRESS_CIDRS
GITLAB_GATEWAY_EGRESS_PORT
GITLAB_GATEWAY_ENABLED
GITLAB_GATEWAY_MEMORY_LIMIT
GITLAB_GATEWAY_MEMORY_REQUEST
GITLAB_GATEWAY_SECRET
GITLAB_TOOL_GROUPS
HTTP_CONNECT_RETRIES
IDENTIFIER_LOOKUPS_BUDGET_S
IDENTIFIER_LOOKUPS_CONCURRENCY
IDENTIFIER_LOOKUPS_ENABLED
IDENTIFIER_LOOKUPS_MAX
IDENTIFIER_LOOKUPS_PACKED_EXCERPTS
IMAGE_SHA
INGEST_AUTHORIZE_FROM_CATALOG
INGEST_CARRY_BATCH
INGEST_COPY_PASSTHROUGH
INGEST_COPY_SERVER_SIDE
INGEST_COPY_STREAMS
INGEST_CPU_LIMIT
INGEST_CPU_REQUEST
INGEST_DEFER_OPTIMIZERS
INGEST_DENSE_REUSE
INGEST_DIRECT_WRITES
INGEST_DROP_OLD_SNAPSHOTS
INGEST_EXTRA_PATCH
INGEST_FINISH_INTERRUPTED_COPY
INGEST_HOLD_BEFORE_SWITCH
INGEST_MAX_TEXT_BYTES
INGEST_MAX_TEXT_LINE_CHARS
INGEST_MEMORY_LIMIT
INGEST_MEMORY_REQUEST
INGEST_REINGEST
INGEST_RETIRE_DOCS
INGEST_SEAL_READERS
INGEST_SEAL_SCHEMA
INGEST_SWAP_INDEX_WAIT_S
INGEST_TEXT_MD_ENABLED
INGEST_TEXT_PHRASE_INDEX_ENABLED
INGEST_TEXT_TXT_ENABLED
INGEST_TIMEOUT
INGEST_UNCOMPRESSED_READS
INGEST_WORKERS
INGEST_WORK_SIZE
INSECURE_REGISTRY
INTERNAL_REGISTRY
INVESTIGATION_READS
KC
LIMITS_FILE
LLM_ANSWER_OUTPUT_CEILING
LLM_BASE_URL
LLM_EFFORT_TRANSPORT
LLM_EXTRA_BODY
LLM_GOAL_COMPACT_AT_TOKENS
LLM_GOAL_WINDOW_TOKENS
LLM_IMAGE_TOKEN_RESERVE
LLM_LARGE_PROMPT_BUDGET_ENABLED
LLM_LENGTH_RETRY_ENABLED
LLM_MAX_CONCURRENT
LLM_MAX_MODEL_LEN
LLM_MODELS_FILE
LLM_MODEL_REASONING
LLM_MODES
LLM_REASONING_EFFORTS
LLM_REASONING_EFFORT_COMPLEX
LLM_REASONING_EFFORT_QUICK
LLM_REASONING_EFFORT_SIMPLE
LLM_REASONING_EFFORT_THOROUGH
LLM_RESERVED_OUTPUT_TOKENS
LLM_STREAM
LLM_TEMPERATURE
LLM_THINKING_RESERVE_TOKENS_COMPLEX
LLM_THINKING_RESERVE_TOKENS_SIMPLE
LLM_TOKEN_COUNT_SOURCE
LLM_TOOLS
LONG_ANSWER_CHECK_PASSED
MANUAL_ACCESS_FILE
METRICS_ENABLED
NAMESPACE
NAME_SWEEP_ENABLED
NAME_SWEEP_MAX_CHUNKS
NAME_SWEEP_TIMEOUT_S
OPENOBSERVE_RETENTION_DAYS
OPENOBSERVE_RUN_AS_ID
OPENWEBUI_ENABLED
OPENWEBUI_HOST
OPENWEBUI_IDP_CA_FILE
OPENWEBUI_IDP_EGRESS_CIDRS
OPENWEBUI_IDP_EGRESS_PORT
OPENWEBUI_OIDC_ADMIN_ROLES
OPENWEBUI_OIDC_ALLOWED_ROLES
OPENWEBUI_OIDC_CLIENT_ID
OPENWEBUI_OIDC_EMAIL_CLAIM
OPENWEBUI_OIDC_GROUP_CLAIM
OPENWEBUI_OIDC_PROVIDER_URL
OPENWEBUI_OIDC_ROLES_CLAIM
OPENWEBUI_OIDC_SCOPES
OPENWEBUI_OIDC_USERNAME_CLAIM
OPENWEBUI_RATINGS_ENABLED
OPENWEBUI_REFERENCES_ENABLED
OPENWEBUI_RETENTION_DAYS
OPENWEBUI_SECRET
OPENWEBUI_STORAGE_SIZE
OTEL_DEPLOYMENT_ENVIRONMENT
OTEL_EXPORTER_OTLP_ENDPOINT
OTEL_SERVICE_NAME
PROMPT_ORDER
PULL_SECRET
QDRANT_CPU_LIMIT
QDRANT_CPU_REQUEST
QDRANT_DATA_SIZE
QDRANT_EXTRA_VALUES
QDRANT_IMAGE
QDRANT_INGEST_TIMEOUT_S
QDRANT_MEMORY_LIMIT
QDRANT_MEMORY_REQUEST
QDRANT_OPERATOR_SECRET_ENABLED
QDRANT_PEER_URLS
QDRANT_RELEASE
QDRANT_REPLICATION_FACTOR
QDRANT_SHARD_NUMBER
QDRANT_SNAPSHOT_SIZE
QDRANT_WRITE_CONSISTENCY_FACTOR
QUERY
QUERY_HEBREW_MARKERS_ENABLED
QUERY_HEBREW_PREFIXES
QUERY_HEBREW_PREFIX_VARIANTS_ENABLED
QUERY_HEBREW_TRAP_SCREEN_ENABLED
READ_WHOLE_BUDGET_S
READ_WHOLE_COMPANIONS
READ_WHOLE_ENABLED
READ_WHOLE_LIBRARIES
READ_WHOLE_MAX_CHUNKS
READ_WHOLE_MAX_DOCUMENTS
READ_WHOLE_PAGE_SIZE
READ_WHOLE_TOKEN_BUDGET
REQUEST_BODY_BUDGET_BYTES
REQUEST_DEADLINE_S
REQUEST_MAX_BODY_BYTES
REQUEST_MAX_CONCURRENT
REQUEST_QUEUE_MAX
REQUEST_QUEUE_WAIT_S
RERANK_BASE_URL
RERANK_BATCH_SIZE
RERANK_CANDIDATES
RERANK_CONCURRENCY
RERANK_ENABLED
RERANK_ENDPOINT_ORDER
RERANK_FUSION_ALPHA
RERANK_IDENTIFIERS_ENABLED
RERANK_MODEL
RERANK_PROMPT
RERANK_TIMEOUT_S
RESEARCH_MAX_PACKED_EXCERPTS
RESEARCH_MAX_ROUNDS
RESEARCH_MAX_SEARCHES
RESEARCH_MODE_ENABLED
RESEARCH_PLAN_EXCERPT_CHARS
RESEARCH_PLAN_MAX_EXCERPTS
RESEARCH_PLAN_MAX_TOKENS
RESEARCH_SELECT_ENABLED
RESEARCH_STAGE_BUDGET_S
RETRIEVE_HEADING_ENTRIES_ENABLED
RETRIEVE_IDENTIFIER_FILL_ENABLED
RETRIEVE_MAX_CHUNKS_PER_DOC
RETRIEVE_MAX_CHUNKS_PER_PAGE
RETRIEVE_NAME_PHRASE_ENABLED
RETRIEVE_NAME_PHRASE_TIMEOUT_MS
RETRIEVE_PREFETCH_LIMIT
RETRIEVE_SPLIT_MERGE
ROUTE_TIMEOUT_S
RRF_K
RRF_SPARSE_BOOST_SYNTAX
RRF_SPARSE_BOOST_TABLE
RRF_WEIGHT_DENSE_IDENTIFIER
RRF_WEIGHT_DENSE_NL
RRF_WEIGHT_SPARSE_IDENTIFIER
RRF_WEIGHT_SPARSE_NL
SERVICEMONITOR_ENABLED
SETTINGS_PRESET
SITE_EVAL_ARMS
SITE_EVAL_CONCURRENCY
SITE_EVAL_ENABLED
SITE_EVAL_MAX_CALLS
SITE_EVAL_PAUSE_S
SITE_EVAL_ROWS
SITE_EVAL_START
SITE_EVAL_STOP_AFTER_FAILURES
SITE_EVAL_WINDOW_MINUTES
SITE_MAP_FILE
SITE_TOOLS_CPU_LIMIT
SITE_TOOLS_CPU_REQUEST
SITE_TOOLS_ENABLED
SITE_TOOLS_MEMORY_REQUEST
SITE_TOOL_AUTHOR_GROUPS
SITE_TOOL_GROUPS
SKOPEO_ARGS
SNAPSHOT_STORAGE_CLASS
SNEAKERNET_GAP_TRUSTED_PUB
SNEAKERNET_KEY_TRUSTED
SNEAKERNET_SIGNING_KEY
SNEAKERNET_TRUSTED_PUB
SPLUNK_EGRESS_CIDRS
SPLUNK_EGRESS_PORT
SPLUNK_GATEWAY_CA_FILE
SPLUNK_GATEWAY_CONFIG_FILE
SPLUNK_GATEWAY_CPU_LIMIT
SPLUNK_GATEWAY_CPU_REQUEST
SPLUNK_GATEWAY_ENABLED
SPLUNK_GATEWAY_MEMORY_LIMIT
SPLUNK_GATEWAY_MEMORY_REQUEST
SPLUNK_GATEWAY_SECRET
SPLUNK_TOOL_GROUPS
STATE_OF_PLAY_ENABLED
STATE_OF_PLAY_MAX_TOKENS
STATE_OF_PLAY_ZOS_STRIP_ENABLED
STORAGE_CLASS
TOOL_RESEARCH_ANSWER_RESERVE_S
TOOL_RESEARCH_AUDIT_SECRET
TOOL_RESEARCH_AUDIT_SECRET_KEY
TOOL_RESEARCH_CODE_LOOKUPS_ENABLED
TOOL_RESEARCH_DEADLINE_S
TOOL_RESEARCH_EARLIER_READS_ENABLED
TOOL_RESEARCH_EARLIER_READS_MAX
TOOL_RESEARCH_ENABLED
TOOL_RESEARCH_FOLLOW_ENABLED
TOOL_RESEARCH_GITLAB_IN_FLIGHT
TOOL_RESEARCH_GITLAB_SECRET
TOOL_RESEARCH_GITLAB_TIMEOUT_S
TOOL_RESEARCH_GUIDANCE_ENABLED
TOOL_RESEARCH_LISTING_ROWS
TOOL_RESEARCH_MAX_GITLAB_CALLS
TOOL_RESEARCH_MAX_SEARCHES
TOOL_RESEARCH_MAX_SOURCE_CALLS
TOOL_RESEARCH_MAX_SPLUNK_CALLS
TOOL_RESEARCH_MAX_STEPS
TOOL_RESEARCH_MAX_ZOS_CALLS
TOOL_RESEARCH_NOTES_ENABLED
TOOL_RESEARCH_PIPE_SECRET
TOOL_RESEARCH_PLAN_EFFORT
TOOL_RESEARCH_PLAN_MAX_TOKENS
TOOL_RESEARCH_READS_PER_STEP
TOOL_RESEARCH_REPLAN_ENABLED
TOOL_RESEARCH_SEARCHES_IN_FLIGHT
TOOL_RESEARCH_SPLUNK_IN_FLIGHT
TOOL_RESEARCH_SPLUNK_PACED_CHECK
TOOL_RESEARCH_SPLUNK_SECRET
TOOL_RESEARCH_SPLUNK_SMF14_15
TOOL_RESEARCH_SPLUNK_SMF30
TOOL_RESEARCH_SPLUNK_SMF62_64
TOOL_RESEARCH_SPLUNK_TIMEOUT_S
TOOL_RESEARCH_STAGE_BUDGET_S
TOOL_RESEARCH_TOOLS
TOOL_RESEARCH_WITHOUT_EXCERPTS_ENABLED
TOOL_RESEARCH_ZOS_IN_FLIGHT
TRACE_QUERY_PASSWORD
TRACE_QUERY_URL
TRACE_QUERY_USER
TRACE_TIMEOUT
WORD_SEARCH_FALLBACK_ENABLED
ZOS_BRIDGE_CPU_LIMIT
ZOS_BRIDGE_CPU_REQUEST
ZOS_BRIDGE_MEMORY_LIMIT
ZOS_BRIDGE_MEMORY_REQUEST
ZOS_BRIDGE_NODES
ZOS_BRIDGE_TOKEN_SECRET
ZOS_FTP_CA_FILE
ZOS_FTP_DATASET_FORM
ZOS_FTP_ENCODING
ZOS_FTP_HOST
ZOS_FTP_HOST_IP
ZOS_FTP_MAX_SESSIONS
ZOS_FTP_MEMBER_FORM
ZOS_FTP_PASSIVE_PORTS
ZOS_FTP_PLAIN_ACCEPTED
ZOS_FTP_PORT
ZOS_FTP_TRANSPORT_MODE
ZOS_READ_AUDIT_SECRET
ZOS_READ_AUDIT_SECRET_KEY
ZOS_READ_DATASET_ALLOWLIST
ZOS_READ_DATASET_ATTRIBUTES
ZOS_READ_DRY_RUN
ZOS_READ_ENABLED
ZOS_READ_ENABLED_TOOLS
ZOS_READ_JAVA_READER
ZOS_READ_JES_JOBNAME_PREFIXES
ZOS_READ_JES_OWNER_PREFIXES
ZOS_READ_LIBRARY_ALLOWLIST
ZOS_READ_PIPE_SECRET
ZOS_READ_PROGRAM_MAP
ZOS_READ_PROGRAM_READER
ZOS_READ_SECRET
ZOS_READ_SPOOL_DDS
ZOS_SYSTEMS_FILE
ZOS_TOOL_GROUPS
ZOWE_MCP_TIMEOUT_S
"
_OPERATOR_ENV_KEYS="$OPERATOR_ENV_KEYS"
_RETIRED_ENV_KEYS="AGENT_ROUTE ANSWER_CUT_OFF_LINE_ENABLED ARGOCD_PROJECT CHAT_CONDENSE_ENABLED GITLAB_GATEWAY_APPROVED_ROLES GITLAB_GATEWAY_AUTH_MODE GITLAB_GATEWAY_IDP_EGRESS_CIDRS GITLAB_GATEWAY_IDP_EGRESS_PORT INGEST_ALIAS_PUBLISH JAEGER_ENABLED JAEGER_QUERY_URL NAME_SWEEP_MAX_PAGES OPENSHIFT_NAMESPACE QDRANT_STORAGE_SIZE QDRANT_TAG QUERY_HEBREW_VARIANT_MAX_TERMS REGISTRY_INTERNAL SPLUNK_GATEWAY_APPROVED_ROLES SPLUNK_GATEWAY_AUTH_MODE SPLUNK_GATEWAY_IDP_EGRESS_CIDRS SPLUNK_GATEWAY_IDP_EGRESS_PORT TEAM_MODEL_EGRESS_CIDRS TEAM_MODEL_EGRESS_PORT TEAM_TOOLS_GROUP_ID UI_ENABLED VLLM_BASE_URL ZOS_READ_APPROVED_ROLES"
# Process-env-only opt-ins (CI_REHEARSAL, AIRGAP_UNVERIFIED_CHECKOUT, MANUAL_ACCESS_OFF_CONFIRMED, gap stage
# declarations): the operator file travels to the gap and is copied between
# workspaces, so their process values are captured readonly here and restored
# after it is read; the file's own assignments are discarded.
readonly _CI_REHEARSAL_PROCESS_ENV="${CI_REHEARSAL:-}"
readonly _AIRGAP_UNVERIFIED_CHECKOUT_PROCESS_ENV="${AIRGAP_UNVERIFIED_CHECKOUT:-}"
readonly _MANUAL_ACCESS_OFF_CONFIRMED_PROCESS_ENV="${MANUAL_ACCESS_OFF_CONFIRMED:-}"
readonly _GAP_PROMOTE_IDENTITY_PROCESS_ENV="${GAP_PROMOTE_IDENTITY:-}"
readonly _GAP_REHEARSAL_INSTALLED_WORKSPACE_PROCESS_ENV="${GAP_REHEARSAL_INSTALLED_WORKSPACE:-}"
readonly _GAP_REHEARSAL_KUBE_CONTEXT_PROCESS_ENV="${GAP_REHEARSAL_KUBE_CONTEXT:-}"
_cli_saved_keys=""
for _k in $OPERATOR_ENV_KEYS; do
    eval "_is_set=\${$_k:+set}"
    if [ -n "$_is_set" ]; then
        eval "_cli_saved_${_k}=\${$_k}"
        _cli_saved_keys="${_cli_saved_keys:+$_cli_saved_keys }$_k"
    fi
done
unset _k _is_set

# Production collection policy preset, lowest precedence (loads before the env
# file; explicit values are restored after). Trees without it must set a policy.
if [ -f scripts/airgap/collection-policy.env ]; then
    # shellcheck disable=SC1091
    . scripts/airgap/collection-policy.env
fi

die() {
    echo "FAIL: $*" >&2
    exit 1
}

# The operator file is data (docs/deploy.md#settings-file): env_file.py reads it, refuses every line that is not
# KEY=value before anything runs, and prints quoted assignments only. An explicit AIRGAP_ENV must load or fail
# closed before any mutation (relative = repo root). Unset: ./airgap.env when present, else env only.
_AIRGAP_ENV_FILE=""
_AIRGAP_ENV_FILE_KEYS=""
if [ -n "${AIRGAP_ENV:-}" ]; then
    { [ -f "$AIRGAP_ENV" ] && [ -r "$AIRGAP_ENV" ]; } ||
        die "AIRGAP_ENV selects '$AIRGAP_ENV' but it is not a readable regular file (fix the path or unset AIRGAP_ENV to use airgap.env/environment-only)"
    _AIRGAP_ENV_FILE="$AIRGAP_ENV"
elif [ -f airgap.env ]; then
    _AIRGAP_ENV_FILE="airgap.env"
fi
if [ -s "$_AIRGAP_ENV_FILE" ]; then
    command -v python3 >/dev/null 2>&1 || die "python3 is required to read $_AIRGAP_ENV_FILE"
    _settings=$(python3 -I -B scripts/airgap/env_file.py "$_AIRGAP_ENV_FILE" "$_OPERATOR_ENV_KEYS" "$_RETIRED_ENV_KEYS") || exit 1
    eval "$_settings"
    unset _settings
fi

_AIRGAP_ENV_CLI_KEYS="$_cli_saved_keys"
for _k in $_cli_saved_keys; do
    eval "${_k}=\${_cli_saved_${_k}}"
    eval "unset _cli_saved_${_k}"
done
unset _k _cli_saved_keys OPERATOR_ENV_KEYS
CI_REHEARSAL=$_CI_REHEARSAL_PROCESS_ENV
AIRGAP_UNVERIFIED_CHECKOUT=$_AIRGAP_UNVERIFIED_CHECKOUT_PROCESS_ENV
MANUAL_ACCESS_OFF_CONFIRMED=$_MANUAL_ACCESS_OFF_CONFIRMED_PROCESS_ENV
# Gap stage declarations: only process-env values survive and stay exported
# (stages run as children, so `export GAP_...=` in airgap.env would declare
# one).
for _k in GAP_PROMOTE_IDENTITY GAP_REHEARSAL_INSTALLED_WORKSPACE GAP_REHEARSAL_KUBE_CONTEXT; do
    eval "_v=\${_${_k}_PROCESS_ENV}"
    if [ -n "$_v" ]; then
        eval "${_k}=\$_v; export ${_k}"
    else
        unset "$_k"
    fi
done
unset _k _v
# Set only by check_manifest_chain, from the origin it authenticated.
unset VERIFIED_RELEASE_ORIGIN
# Set only by check_gap_release_stage for a declared promotion.
unset _GAP_PROMOTION_DECLARED _GAP_PROMOTION_TEXT
# Set only by refuse_unknown_keys, which reads the operator file once.
unset _UNKNOWN_KEYS

# Export non-empty operator keys and retired keys (so child validators refuse
# them); CI_REHEARSAL and AIRGAP_UNVERIFIED_CHECKOUT stay process-env-only.
export_operator_env() {
    for _eoe_k in $_OPERATOR_ENV_KEYS $_RETIRED_ENV_KEYS; do
        eval "_eoe_v=\${$_eoe_k:-}"
        if [ -n "$_eoe_v" ]; then
            eval "export $_eoe_k"
        fi
    done
    unset _eoe_k _eoe_v
}

# Models file (LLM_MODELS_FILE): the default model's settings become ordinary keys here, before
# anything reads one. models_file.py reads the YAML strictly and refuses a model setting left in
# the operator file or the environment. AIRGAP_MODELS carries what the ordinary keys cannot (ids,
# labels, the file's digest); it is never taken from the caller. Unset, a models.yaml beside the
# operator file is refused, not ignored: somebody expects it to count.
unset AIRGAP_MODELS
_AIRGAP_ENV_MODEL_KEYS=""
if [ -n "${LLM_MODELS_FILE:-}" ]; then
    command -v python3 >/dev/null 2>&1 || die "python3 is required for LLM_MODELS_FILE"
    _models=$(
        export_operator_env
        python3 -I -B scripts/airgap/models_file.py "$_AIRGAP_ENV_FILE" "$LLM_MODELS_FILE" "$_AIRGAP_ENV_CLI_KEYS"
    ) || exit 1
    eval "$_models"
else
    case $_AIRGAP_ENV_FILE in */*) _models=${_AIRGAP_ENV_FILE%/*}/models.yaml ;; *) _models=models.yaml ;; esac
    { [ ! -e "$_models" ] && [ ! -L "$_models" ]; } ||
        die "models.yaml is beside the operator file but LLM_MODELS_FILE is not set, so it would not count: set LLM_MODELS_FILE=models.yaml in the operator file, or move the file away"
fi
unset _models

# Settings preset (SETTINGS_PRESET, docs/deploy.md#settings-preset): each key of the chosen list that has no
# value yet gets the listed one here, before anything reads it. The shell, the operator file and the models
# file have been read, so a value from any of them wins.
if [ -n "${SETTINGS_PRESET:-}" ]; then
    command -v python3 >/dev/null 2>&1 || die "python3 is required for SETTINGS_PRESET"
    _preset=$(export_operator_env; python3 -I -B scripts/airgap/presets.py) || exit 1
    eval "$_preset"
    unset _preset
fi

# Limits file (LIMITS_FILE, docs/deploy.md#limits-file): limits that have no operator key. limits_file.py
# reads it as strictly; each changed limit is then exported under the name its pods read it by, and
# AIRGAP_LIMITS carries them for the values mapper. Those names are refused from any other place, so
# that a value which no pod would get never passes for one.
unset AIRGAP_LIMITS
LIMIT_ENV_NAMES="CHAT_MAX_BODY_CHARS GENERATIONS_TIMEOUT HEALTH_EMBED_TIMEOUT_S INGEST_JOB_DEADLINE_S INGEST_JOB_RETRIES INGEST_SCAN_PAGE_SIZE INGEST_UPSERT_STREAMS LIMIT_CHAT_KEPT_CITATIONS LIMIT_CHAT_KEPT_NAMES_CHARS LIMIT_GITLAB_MAX_READ_BYTES LIMIT_GUIDANCE_MAX_KINDS LIMIT_GUIDANCE_MAX_SYSTEMS LIMIT_INGEST_INDEX_BUILD_WAIT_S LIMIT_PLAN_EXCERPTS LIMIT_PLAN_EXCERPT_CHARS LIMIT_READS_PLANNER_CHARS LIMIT_READS_WINDOW_SHARE LIMIT_RERANK_PASSAGE_CHARS LIMIT_SEARCH_MESSAGE_IDENTIFIERS LIMIT_SPLUNK_MAX_RESULT_BYTES LIMIT_SPLUNK_MAX_ROWS LIMIT_ZOS_MAX_REFUSED_NAMES LIMIT_ZOS_MAX_REFUSED_NAMES_PER_PERSON MCP_FTP_LISTING_MAX_LINES MCP_FTP_MAX_BYTES MCP_FTP_SPOOL_STREAM_MAX_BYTES OPENOBSERVE_MEMORY_LIMIT OPENOBSERVE_STORAGE_SIZE OTEL_SAMPLE_RATIO QDRANT_TIMEOUT_S RAG_CHAT_MAX_BODY_CHARS ROLLOUT_WAIT_S TOOL_RESEARCH_MAX_SPLUNK_TEMPLATES ZOWE_MCP_MAX_BYTES"
for _k in $LIMIT_ENV_NAMES; do
    eval "_v=\${$_k:-}"
    [ -n "$_v" ] || continue
    [ -n "${LIMITS_FILE:-}" ] ||
        die "$_k is a limit, not a key of the operator file or the environment: set it in limits.yaml (docs/deploy.md#limits-file)"
    export "${_k?}"
done
unset _k _v
if [ -n "${LIMITS_FILE:-}" ]; then
    command -v python3 >/dev/null 2>&1 || die "python3 is required for LIMITS_FILE"
    _limits=$(python3 -I -B scripts/airgap/limits_file.py "$_AIRGAP_ENV_FILE" "$LIMITS_FILE" "$_OPERATOR_ENV_KEYS") || exit 1
    eval "$_limits"
else
    case $_AIRGAP_ENV_FILE in */*) _limits=${_AIRGAP_ENV_FILE%/*}/limits.yaml ;; *) _limits=limits.yaml ;; esac
    { [ ! -e "$_limits" ] && [ ! -L "$_limits" ]; } ||
        die "limits.yaml is beside the operator file but LIMITS_FILE is not set, so it would not count: set LIMITS_FILE=limits.yaml in the operator file, or move the file away"
fi
unset _limits

# Systems file (ZOS_SYSTEMS_FILE, docs/deploy.md#systems-file): several z/OS systems, one connector for each
# service user. systems_file.py reads it as strictly and refuses it beside the single-system keys. AIRGAP_SYSTEMS
# carries the entries; ZOS_TOOL_GROUPS becomes every group that an entry names.
unset AIRGAP_SYSTEMS
if [ -n "${ZOS_SYSTEMS_FILE:-}" ]; then
    command -v python3 >/dev/null 2>&1 || die "python3 is required for ZOS_SYSTEMS_FILE"
    _systems=$(
        export_operator_env
        python3 -I -B scripts/airgap/systems_file.py "$_AIRGAP_ENV_FILE" "$ZOS_SYSTEMS_FILE" "$_AIRGAP_ENV_CLI_KEYS"
    ) || exit 1
    eval "$_systems"
else
    case $_AIRGAP_ENV_FILE in */*) _systems=${_AIRGAP_ENV_FILE%/*}/systems.yaml ;; *) _systems=systems.yaml ;; esac
    { [ ! -e "$_systems" ] && [ ! -L "$_systems" ]; } ||
        die "systems.yaml is beside the operator file but ZOS_SYSTEMS_FILE is not set, so it would not count: set ZOS_SYSTEMS_FILE=systems.yaml in the operator file, or move the file away"
fi
unset _systems

# AIRGAP_DRYRUN is a safety interlock, normalized once to 1/0; any other
# spelling (" 1", "1\n", "on") is refused rather than run live.
case "${AIRGAP_DRYRUN:-}" in
    "") AIRGAP_DRYRUN=0 ;;
    1|[Tt][Rr][Uu][Ee]|[Yy][Ee][Ss]) AIRGAP_DRYRUN=1 ;;
    0|[Ff][Aa][Ll][Ss][Ee]|[Nn][Oo]) AIRGAP_DRYRUN=0 ;;
    *) die "AIRGAP_DRYRUN must be one of 1/true/yes (preview) or 0/false/no (live); refusing to guess" ;;
esac
export AIRGAP_DRYRUN

# CI-rehearsal overrides bypass the release checks: refused unless the process
# env sets CI_REHEARSAL=1. $1 = override variable; $2 = site keys to use instead.
require_ci_rehearsal() {
    [ "${CI_REHEARSAL:-}" = "1" ] ||
        die "$1 is a CI-rehearsal override and is refused on the release path (set CI_REHEARSAL=1 in the process environment only in a disposable lab, never in the air gap)${2:+; a site sets $2 in airgap.env instead}"
}

QDRANT_SIZING_KEYS="QDRANT_DATA_SIZE QDRANT_SNAPSHOT_SIZE QDRANT_CPU_REQUEST QDRANT_MEMORY_REQUEST QDRANT_CPU_LIMIT QDRANT_MEMORY_LIMIT"
INGEST_SIZING_KEYS="INGEST_CPU_REQUEST INGEST_MEMORY_REQUEST INGEST_CPU_LIMIT INGEST_MEMORY_LIMIT"

require_env() {
    _missing=""
    for key in "$@"; do
        eval "val=\${$key:-}"
        [ -n "$val" ] || _missing="${_missing:+$_missing }$key"
    done
    [ -z "$_missing" ] || die "required variables unset: $_missing (copy airgap.env.example to airgap.env and edit it)"
}

# vllm embedding mode refuses a blank attestation at ingest preflight and
# agent startup; whitespace-only fails here first, before any mutation.
require_embed_revision() {
    case "${EMBED_MODEL_REVISION:-}" in
        *[![:space:]]*) ;;
        *) die "EMBED_MODEL_REVISION must be a non-blank immutable model/config revision for ${EMBED_MODEL:-?} (a gateway alias is mutable and a dimension is not an identity)" ;;
    esac
}

# One complete tuple of positive integers; write consistency above replication
# is unsatisfiable. $1 = required (mutation path) or optional (read-only callers).
validate_collection_policy() {
    _mode=${1:-required}
    _missing=""
    for _key in QDRANT_SHARD_NUMBER QDRANT_REPLICATION_FACTOR QDRANT_WRITE_CONSISTENCY_FACTOR; do
        eval "_val=\${$_key:-}"
        if [ -z "$_val" ]; then
            _missing="${_missing:+$_missing }$_key"
            continue
        fi
        case "$_val" in
            *[!0-9]*) die "$_key must be a positive integer (got '$_val')" ;;
        esac
        if [ "$_val" -lt 1 ] 2>/dev/null; then
            die "$_key must be a positive integer (got '$_val')"
        fi
    done
    if [ -n "$_missing" ]; then
        if [ "$_mode" = "optional" ]; then
            unset _key _val _missing
            return 0
        fi
        die "collection distribution policy is incomplete (missing: $_missing) — select all three of QDRANT_SHARD_NUMBER/QDRANT_REPLICATION_FACTOR/QDRANT_WRITE_CONSISTENCY_FACTOR (production preset: 6/3/2 in scripts/airgap/collection-policy.env; one-node rehearsal: 1/1/1 explicitly); see airgap.env.example"
    fi
    if [ "${QDRANT_WRITE_CONSISTENCY_FACTOR}" -gt "${QDRANT_REPLICATION_FACTOR}" ]; then
        die "QDRANT_WRITE_CONSISTENCY_FACTOR=${QDRANT_WRITE_CONSISTENCY_FACTOR} exceeds QDRANT_REPLICATION_FACTOR=${QDRANT_REPLICATION_FACTOR}: writes could never acknowledge"
    fi
    unset _key _val _missing
}

# The ingest refuses, before it reads the corpus, a distribution policy other than 1/1/1
# with no direct peer endpoint in QDRANT_PEER_URLS (run_ingest.placement_lacks_peer_endpoints):
# publication certifies placement only through those endpoints. Refuse that input here
# too, with one fixed message. Runs after validate_collection_policy required, so the
# tuple is complete; compared as numbers (01 is 1). An entry counts exactly as the ingest
# counts it (Settings.qdrant_peer_endpoints: split on commas, Python str.strip(), empties
# dropped), so whitespace beyond ASCII is no endpoint here either.
refuse_policy_without_peers() {
    if [ "$QDRANT_SHARD_NUMBER" -eq 1 ] && [ "$QDRANT_REPLICATION_FACTOR" -eq 1 ] && \
        [ "$QDRANT_WRITE_CONSISTENCY_FACTOR" -eq 1 ]; then
        return 0
    fi
    command -v python3 >/dev/null 2>&1 || die "python3 is required for the peer endpoint check"
    if QDRANT_PEER_URLS="${QDRANT_PEER_URLS:-}" python3 -I -B -c 'import os, sys
raw = os.environb.get(b"QDRANT_PEER_URLS", b"").decode("utf-8", "surrogateescape")
sys.exit(0 if any(part.strip() for part in raw.split(",")) else 1)'; then
        return 0
    fi
    die "QDRANT_PEER_URLS is empty but the collection distribution policy is not 1/1/1: an ingest would refuse to publish, because replica placement is certified only through direct peer endpoints. Set QDRANT_PEER_URLS to every Qdrant peer's direct REST URL, comma-separated (airgap.env.example shows the form), or select 1/1/1 for a one-node install (docs/deploy.md#collection-policy)"
}

# Strict boolean: empty = $2, true/1/yes or false/0/no, else die before render.
# Prints true|false; the die in a substitution aborts the caller under set -e.
bool_flag() {
    eval "_raw=\${$1:-}"
    case "$_raw" in
        "") _val=$2 ;;
        [Tt][Rr][Uu][Ee]|1|[Yy][Ee][Ss]) _val=true ;;
        [Ff][Aa][Ll][Ss][Ee]|0|[Nn][Oo]) _val=false ;;
        *) die "$1 must be true/false (got '$_raw')" ;;
    esac
    unset _raw
    printf '%s' "$_val"
}

# Retired keys refuse with a fixed migration message (model_config.RETIRED_KEYS)
# before any change, and so does a misspelt key (refuse_unknown_keys). Values are never printed.
# Every script that changes or proves something calls this first. The same call refuses a site tunable given
# as KEY=value on the task command line, which the Task bridge would drop without a word:
# the runner wrapper exports the names it saw (RUN_TASK_VARIABLE_NAMES), never a value.
refuse_retired_keys() {
    command -v python3 >/dev/null 2>&1 || die "python3 is required for the retired-key check"
    # shellcheck disable=SC2086
    export $_RETIRED_ENV_KEYS OTEL_EXPORTER_OTLP_ENDPOINT
    # shellcheck disable=SC2086
    ! any_set $_RETIRED_ENV_KEYS OTEL_EXPORTER_OTLP_ENDPOINT RUN_TASK_VARIABLE_NAMES ||
        python3 -I -B scripts/airgap/model_config.py --retired-keys || exit 1
    refuse_unknown_keys >/dev/null # the notices are for validate and deploy, which call it again
}

# Whether one of the named variables holds something. A check that reads only these has nothing to refuse and
# nothing to say while none does, so its program is not started: every script runs the retired-key check first.
any_set() {
    for _any_k in "$@"; do
        eval "[ -z \"\${$_any_k:-}\" ]" || return 0
    done
    return 1
}

# A misspelt key would silently keep its default. A name in the operator file that is close to a key
# and that nothing can use refuses; any other unknown name is a notice
# (docs/deploy.md#unknown-keys). Names only.
refuse_unknown_keys() {
    [ -f "${_AIRGAP_ENV_FILE:-}" ] || return 0
    [ -n "${_UNKNOWN_KEYS+read}" ] ||
        _UNKNOWN_KEYS=$(python3 -I -B scripts/airgap/env_file.py --unknown "$_AIRGAP_ENV_FILE" "$_OPERATOR_ENV_KEYS" "$_RETIRED_ENV_KEYS") || exit 1
    [ -z "$_UNKNOWN_KEYS" ] || printf '%s\n' "$_UNKNOWN_KEYS"
}

enforce_product_rules() {
    refuse_retired_keys
    [ "${EMBED_MODE:-}" != "hash" ] || die "EMBED_MODE=hash is CI/dev only; air-gap uses the in-cluster vLLM endpoint"
}

# Secret names land in sed replacements and manifests: DNS-subdomain charset
# only (a sed `&` would rewrite the manifest). $1 = value, $2 = name; empty ok.
check_secret_name() {
    case "$1" in
        "") ;;
        *[!a-z0-9.-]*) die "$2 must be a DNS-subdomain name (lowercase alphanumerics, '-', '.'), got '$1'" ;;
    esac
}

# map_values.py observability() owns these decisions, so shell gates and chart
# agree. Sets OTEL_ENDPOINT_RESOLVED (empty = bundled or off), OTEL_TRACING_ENABLED,
# OTEL_BUNDLED (1 = chart OpenObserve), OTEL_COLLECTOR (1 = bundled and METRICS_ENABLED),
# SERVICEMONITOR_DEPLOY (1/0).
resolve_observability() {
    command -v python3 >/dev/null 2>&1 || die "python3 is required for observability decisions"
    export OTEL_EXPORTER_OTLP_ENDPOINT SERVICEMONITOR_ENABLED METRICS_ENABLED
    _decisions=$(python3 -I -B scripts/airgap/map_values.py --bundle-decisions) ||
        die "observability configuration refused (see the message above)"
    eval "$_decisions"
    unset _decisions
    export OTEL_ENDPOINT_RESOLVED OTEL_TRACING_ENABLED OTEL_BUNDLED OTEL_COLLECTOR SERVICEMONITOR_DEPLOY
}

# Trace query for airgap:smoke (ADR-0006): bundled tracing defaults to in-cluster
# OpenObserve, credentials read from Secret openobserve-credentials at call time
# (never printed or on argv, not read in dry-run); an explicit TRACE_QUERY_URL wins,
# explicit credentials only as a user and password pair. Needs $KC.
_read_oo_secret_key() {
    _oo_b64=$(timeout -k 5 "${AIRGAP_TEST_CLIENT_LIMIT_S:-30}" $KC -n "$NAMESPACE" get secret openobserve-credentials \
        -o "jsonpath={.data['$1']}" 2>/dev/null) || return 1
    [ -n "$_oo_b64" ] || return 1
    printf '%s' "$_oo_b64" | base64 -d 2>/dev/null
}
resolve_trace_query() {
    [ "${OTEL_TRACING_ENABLED:-0}" = "1" ] || return 0
    # External collector: no default; smoke refuses empty values itself.
    if [ "${OTEL_BUNDLED:-1}" != "1" ]; then
        export TRACE_QUERY_URL TRACE_QUERY_USER TRACE_QUERY_PASSWORD
        return 0
    fi
    # Empty counts as unset (the task runner exports every operator key).
    TRACE_QUERY_URL=${TRACE_QUERY_URL:-http://openobserve:5080}
    export TRACE_QUERY_URL
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    if [ -z "${TRACE_QUERY_USER:-}" ] || [ -z "${TRACE_QUERY_PASSWORD:-}" ]; then
        TRACE_QUERY_USER=$(_read_oo_secret_key root-user-email) &&
            TRACE_QUERY_PASSWORD=$(_read_oo_secret_key root-user-password) ||
            die "E_OPENOBSERVE_CREDENTIALS: cannot read root-user-email and root-user-password from Secret openobserve-credentials"
    fi
    export TRACE_QUERY_USER TRACE_QUERY_PASSWORD
}

# Load the release's OpenObserve dashboard from the agent pod, which reaches OpenObserve and holds
# this release's loader and file (scripts/load_dashboard.py). The credentials go from the Secret to
# the loader's stdin. Prints one line, the result or the reason, and returns 1 on a failure: a
# release never fails on its dashboard, so nothing here dies, and each of its three client
# calls has a time limit on this host (AIRGAP_TEST_CLIENT_LIMIT_S: test-only override).
load_dashboard() {
    _dash_login=$(_read_oo_secret_key root-user-email && printf ':' && _read_oo_secret_key root-user-password) || {
        echo "cannot read root-user-email and root-user-password from Secret openobserve-credentials"
        return 1
    }
    _dash_rc=0
    _dash_line=$(printf '%s\n' "$_dash_login" |
        timeout -k 5 "${AIRGAP_TEST_CLIENT_LIMIT_S:-90}" $KC -n "$NAMESPACE" exec -i deploy/rag-agent -c agent -- \
            python3 -I /app/scripts/load_dashboard.py --url http://openobserve:5080 --auth-stdin 2>/dev/null) || _dash_rc=$?
    unset _dash_login
    case "$_dash_rc" in 124 | 137) _dash_line="the load did not end in time and was stopped" ;; esac
    printf '%s\n' "${_dash_line:-the loader did not run in the agent pod (it needs exec on deploy/rag-agent)}"
    [ -n "$_dash_line" ] && [ "$_dash_rc" -eq 0 ]
}

resolve_aliases() {
    INTERNAL_REGISTRY=${INTERNAL_REGISTRY:-}
    NAMESPACE=${NAMESPACE:-mainframe-rag}
    QDRANT_RELEASE=${QDRANT_RELEASE:-qdrant}
    IMAGE_SHA=${IMAGE_SHA:-}
    if [ -z "$IMAGE_SHA" ]; then
        if git rev-parse HEAD >/dev/null 2>&1; then
            IMAGE_SHA=$(git rev-parse HEAD)  # full SHA: must equal the GHCR tag
        fi
    fi
    # Per-operation URLs win over the shared base (which already includes /v1).
    case "${GATEWAY_BASE_URL:-}" in
        ""|http://*|https://*) ;;
        *) die "GATEWAY_BASE_URL must begin with http:// or https://" ;;
    esac
    EMBED_BASE_URL=${EMBED_BASE_URL:-${GATEWAY_BASE_URL:-}}
    LLM_BASE_URL=${LLM_BASE_URL:-${GATEWAY_BASE_URL:-}}
    RERANK_BASE_URL=${RERANK_BASE_URL:-${GATEWAY_BASE_URL:-}}
    CONTEXT_LLM_BASE_URL=${CONTEXT_LLM_BASE_URL:-${GATEWAY_BASE_URL:-}}
    case "${GATEWAY_API_KEY_SECRET_KEY:-}" in
        "") ;;
        *[!A-Za-z0-9._-]*) die "GATEWAY_API_KEY_SECRET_KEY must be a Kubernetes Secret data key" ;;
        *)
            [ "${#GATEWAY_API_KEY_SECRET_KEY}" -le 253 ] || die "GATEWAY_API_KEY_SECRET_KEY is too long"
            [ -n "${GATEWAY_API_KEY_SECRET:-}" ] || die "GATEWAY_API_KEY_SECRET_KEY requires GATEWAY_API_KEY_SECRET"
            ;;
    esac
}

validate_model_config() {
    command -v python3 >/dev/null 2>&1 || die "python3 is required for model configuration validation"
    export_operator_env
    python3 -I -B scripts/airgap/model_config.py
}

# Qdrant data scratch and snapshots live on block storage; NFS is refused for
# both the data class and the snapshot class (the latter defaults to the former).
refuse_nfs_storage() {
    case "${STORAGE_CLASS:-}" in
        *[Nn][Ff][Ss]*)
            die "STORAGE_CLASS='${STORAGE_CLASS}' looks like NFS — Qdrant-adjacent volumes require RWO block storage"
            ;;
    esac
    case "${SNAPSHOT_STORAGE_CLASS:-}" in
        *[Nn][Ff][Ss]*)
            die "SNAPSHOT_STORAGE_CLASS='${SNAPSHOT_STORAGE_CLASS}' looks like NFS — Qdrant snapshot volumes require RWO block storage"
            ;;
    esac
}

# Helm-bound operator strings must fully match ERE $2, so a comma, brace, space
# or '=' cannot split into a second value. $1 = variable, $3 = description,
# $4 = the name the refusal shows (default $1).
# Empty is skipped (require_env's job).
check_value_syntax() {
    eval "_cv=\${$1:-}"
    [ -z "$_cv" ] && { unset _cv; return 0; }
    if [ "${#_cv}" -gt 253 ] || ! printf '%s\n' "$_cv" | grep -Eq "^($2)\$" ||
        [ "$(printf '%s\n' "$_cv" | wc -l)" -ne 1 ]; then
        unset _cv
        die "${4:-$1} must be $3"
    fi
    unset _cv
}

validate_helm_inputs() {
    _dns='[a-z0-9]([-a-z0-9.]*[a-z0-9])?'
    check_value_syntax STORAGE_CLASS "$_dns" "a DNS-1123 name (lowercase alphanumerics, '-', '.')"
    check_value_syntax SNAPSHOT_STORAGE_CLASS "$_dns" "a DNS-1123 name (lowercase alphanumerics, '-', '.')"
    check_value_syntax QDRANT_RELEASE '[a-z0-9]([-a-z0-9]*[a-z0-9])?' "a DNS-1123 label (lowercase alphanumerics, '-')"
    # The tag derived from QDRANT_IMAGE (QDRANT_TAG is retired), so the refusal names QDRANT_IMAGE.
    check_value_syntax QDRANT_IMAGE_TAG '[A-Za-z0-9_][A-Za-z0-9._-]{0,127}' "an image whose tag is letters, digits, '_', '.', '-'" QDRANT_IMAGE
    check_value_syntax INTERNAL_REGISTRY '[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:[0-9]{1,5})?(/[a-z0-9]+([._-][a-z0-9]+)*)*' "host[:port][/path] with no spaces, commas or '='"
    unset _dns
    # Malformed sizing or limit < request fails before any cluster change.
    # shellcheck disable=SC2086
    export $QDRANT_SIZING_KEYS
    # with_qdrant_overrides reads the result.
    _QDRANT_SIZING=""
    # shellcheck disable=SC2086
    ! any_set $QDRANT_SIZING_KEYS || _QDRANT_SIZING=$(python3 -I -B scripts/airgap/model_config.py --qdrant-sizing) || exit 1
}

# kubectl preferred, oc fallback — same choice in deploy/ingest/validate/smoke.
kc() {
    if command -v kubectl >/dev/null 2>&1; then echo kubectl; else echo oc; fi
}

# Packed MANIFEST lookup: dist/ (bootstrap copy) or ../ (unpack next to clone).
find_manifest() {
    if [ -f dist/MANIFEST.txt ]; then
        echo "dist/MANIFEST.txt"
    elif [ -f ../MANIFEST.txt ]; then
        echo "../MANIFEST.txt"
    fi
}

# The one reader of MANIFEST.txt and SHA256SUMS (release_facts.py lists the
# questions; docs/deploy.md §4). Prints the answer. Status 3: the fact or entry
# is absent; any other failure: the file is refused. It prints no message and a
# caller never reads the file another way: each prints its own fixed line.
release_fact() {
    python3 -I "$REPO_ROOT/scripts/airgap/release_facts.py" "$@"
}

# IMAGE_SHA must equal the packed MANIFEST sha (deploy/ingest/generations; silent
# on success, skipped without $MANIFEST or in dry-run). An empty IMAGE_SHA never
# matches, whatever the MANIFEST names. validate.sh and load.sh keep their own variants.
check_manifest_sha() {
    if [ -n "${MANIFEST:-}" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ]; then
        packed_sha=$(release_fact fact "$MANIFEST" sha) || packed_sha=""
        { [ -n "${IMAGE_SHA:-}" ] && [ "$IMAGE_SHA" = "$packed_sha" ]; } || \
            die "IMAGE_SHA=${IMAGE_SHA:-} does not match the packed MANIFEST sha ($packed_sha) — wrong SHA for this sneakernet bundle"
    fi
}

# Bundle evidence next to a missing MANIFEST: dist/SHA256SUMS alone, or
# ../SHA256SUMS only when it lists MANIFEST.txt (a refused entry is still
# evidence). Evidence only makes the guard refuse.
has_bundle_evidence() {
    [ -f dist/SHA256SUMS ] && return 0
    [ -f ../SHA256SUMS ] || return 1
    _hbe_rc=0
    release_fact checksum ../SHA256SUMS MANIFEST.txt >/dev/null || _hbe_rc=$?
    [ "$_hbe_rc" -ne 3 ]
}

# Release trust anchors as <origin>:<variable>. Only the anchor for the origin
# a MANIFEST's signed `origin:` line declares may vouch for it, so neither key
# passes as the other origin. Anchors live outside workspaces and bundles
# (ADR-0009 §8); variable names, since a path is never printed.
RELEASE_TRUST_ANCHOR_VARS="upstream:SNEAKERNET_TRUSTED_PUB gap:SNEAKERNET_GAP_TRUSTED_PUB"

release_anchor_var() {
    for _rav_pair in $RELEASE_TRUST_ANCHOR_VARS; do
        if [ "${_rav_pair%%:*}" = "$1" ]; then
            echo "${_rav_pair#*:}"; unset _rav_pair; return 0
        fi
    done
    unset _rav_pair
    return 1
}

# $1 = MANIFEST; prints its origin. Exactly one `origin: upstream|gap` line,
# byte for byte. Status 1: none (or no MANIFEST); 2: repeated, malformed, unknown.
manifest_origin() {
    [ -f "$1" ] || return 1
    _mo_rc=0
    release_fact origin "$1" || _mo_rc=$?
    case "$_mo_rc" in
        0) ;;
        3) unset _mo_rc; return 1 ;;
        *) unset _mo_rc; return 2 ;;
    esac
    unset _mo_rc
}

_physical_path() {
    case "$1" in
        */*) _pp_dir=${1%/*}; [ -n "$_pp_dir" ] || _pp_dir=/ ;;
        *) _pp_dir=. ;;
    esac
    _pp_dir=$(cd -P -- "$_pp_dir" && pwd -P) || return 1
    printf '%s/%s\n' "${_pp_dir%/}" "${1##*/}"
    unset _pp_dir
}

# Every configured anchor, checked each use (never cached): a readable regular
# non-link file outside the checkout and bundle dir $1 (never from the artifact
# it verifies); no two hold the same key. Messages name variables only.
check_release_anchors() {
    _ra_root=$(cd -P -- "$REPO_ROOT" && pwd -P)
    _ra_bundle=$(cd -P -- "$1" && pwd -P)
    _ra_ids=""
    for _ra_pair in $RELEASE_TRUST_ANCHOR_VARS; do
        _ra_var=${_ra_pair#*:}
        eval "_ra_path=\${$_ra_var:-}"
        [ -n "$_ra_path" ] || continue
        { [ -f "$_ra_path" ] && [ -r "$_ra_path" ]; } || \
            die "release trust anchor $_ra_var is not a readable file — point it at the release signing public key obtained out of band (docs/release-verification.md)"
        [ ! -L "$_ra_path" ] || \
            die "release trust anchor $_ra_var is a link — point it at the plain key file itself, outside the checkout and the bundle (/work/anchors on the bastion)"
        _ra_real=$(_physical_path "$_ra_path") || \
            die "release trust anchor $_ra_var is not a readable file — point it at the release signing public key obtained out of band (docs/release-verification.md)"
        case "$_ra_real" in
            "$_ra_root"/*|"$_ra_bundle"/*)
                die "release trust anchor $_ra_var lies inside the executing checkout or the bundle it would verify — an anchor never comes from the artifact it vouches for; keep it outside both (/work/anchors on the bastion)" ;;
        esac
        # Key identity, not bytes: the same key re-encoded is the same key.
        _ra_id=$({ openssl pkey -pubin -in "$_ra_path" -outform DER 2>/dev/null || cat -- "$_ra_path"; } | sha256sum | awk '{print $1}')
        for _ra_prev in $_ra_ids; do
            [ "${_ra_prev%%:*}" != "$_ra_id" ] || \
                die "release trust anchors ${_ra_prev#*:} and $_ra_var hold the same key — the upstream and gap release keys must differ, or a gap release could pass as upstream; fix the anchor files"
        done
        _ra_ids="$_ra_ids $_ra_id:$_ra_var"
    done
    unset _ra_root _ra_bundle _ra_ids _ra_pair _ra_var _ra_path _ra_real _ra_id _ra_prev
}

# $1 = bundle dir, $2 = origin. Validates anchors, requires that origin's anchor
# to equal the bundled key byte for byte; prints the anchor path.
_pin_bundle_key() {
    check_release_anchors "$1"
    _pk_var=$(release_anchor_var "$2") || die "unknown release origin — refusing to guess"
    eval "_pk_path=\${$_pk_var:-}"
    [ -n "$_pk_path" ] || \
        die "no release trust anchor is configured for the bundle's origin ($2) — set $_pk_var to the $2 release signing public key obtained out of band (docs/release-verification.md); trust on first use never establishes a release"
    cmp -s "$_pk_path" "$1/sneakernet-signing.pub" || \
        die "bundle pubkey does not match $_pk_var, the release trust anchor for the bundle's origin ($2) — untrusted bundle; use the signed release bundle or fix the anchor"
    printf '%s\n' "$_pk_path"
    unset _pk_var _pk_path
}

# $1 = bundle dir, $2 = declared origin: its anchor is configured, equals the
# bundled key and verifies the SHA256SUMS signature. Fixed messages.
verify_release_anchor() {
    _anchor_path=$(_pin_bundle_key "$1" "$2") || exit 1
    openssl dgst -sha256 -verify "$_anchor_path" -signature "$1/SHA256SUMS.sig" "$1/SHA256SUMS" >/dev/null 2>&1 || \
        die "SHA256SUMS signature verification failed for the packed MANIFEST — do not trust this bundle; rerun bootstrap.sh from the signed bundle"
    unset _anchor_path
}

# $1 = MANIFEST, $2 = verified origin. gap: gap_base, gap_issue, gap_tag and
# gap_tree each exactly once and valid; upstream: none. Fixed messages.
check_manifest_gap_fields() {
    release_fact gap-fields "$1" "$2" >/dev/null || {
        if [ "$2" = upstream ]; then
            die "packed MANIFEST declares origin: upstream but carries gap release metadata (gap_base/gap_issue/gap_tag/gap_tree) — do not trust this bundle"
        fi
        die "packed MANIFEST declares origin: gap but is missing or has malformed gap metadata (gap_base, gap_issue, gap_tag and gap_tree are each required once) — use a bundle packed by release.sh"
    }
}

# $1 = MANIFEST, $2 = verified|unverified; sets _rro_origin. A missing origin
# is refused (upstream with a notice only under the connected opt-out). Shared
# with the dry-run read, so a preview refuses what the real run refuses.
read_release_origin() {
    _rro_rc=0
    _rro_origin=$(manifest_origin "$1") || _rro_rc=$?
    if [ "$_rro_rc" -eq 1 ] && [ "$2" = unverified ]; then
        _rro_origin=upstream
        echo "Notice: packed MANIFEST declares no release origin — read as upstream (AIRGAP_UNVERIFIED_CHECKOUT=1, connected rehearsal only)" >&2
    elif [ "$_rro_rc" -eq 1 ]; then
        die "packed MANIFEST declares no release origin (origin: upstream or origin: gap) — it was not packed by a release this checkout's guard knows; use a signed bundle packed by this release"
    elif [ "$_rro_rc" -ne 0 ]; then
        die "packed MANIFEST declares its release origin more than once or with an unknown value — exactly one line, origin: upstream or origin: gap, is accepted; use the signed bundle's MANIFEST.txt"
    fi
    unset _rro_rc
}

# Signature/checksum chain for the trusted MANIFEST (docs/deploy.md §4). $1 =
# MANIFEST (SHA256SUMS, .sig, sneakernet-signing.pub beside it), $2 = guard mode,
# $3 = accepted origins (default "upstream gap"). Checksum first, so an edited
# origin reads as an edit; the signature then authenticates the origin line.
check_manifest_chain() {
    _chain_dir=$(dirname -- "$1")
    for _chain_f in SHA256SUMS SHA256SUMS.sig sneakernet-signing.pub; do
        [ -f "$_chain_dir/$_chain_f" ] || \
            die "packed MANIFEST is not backed by a signed bundle (SHA256SUMS, SHA256SUMS.sig and sneakernet-signing.pub must sit next to it) — rerun bootstrap.sh from the signed bundle; an unsigned MANIFEST never establishes a release"
    done
    command -v openssl >/dev/null 2>&1 || die "openssl is required to verify the bundle signature"
    _chain_want=$(release_fact checksum "$_chain_dir/SHA256SUMS" MANIFEST.txt) || _chain_want=""
    _chain_have=$(sha256sum "$1" | awk '{print $1}')
    { [ -n "$_chain_want" ] && [ "$_chain_want" = "$_chain_have" ]; } || \
        die "packed MANIFEST does not match its signed checksum entry (edited, or not listed exactly once) — rerun bootstrap.sh from the signed bundle"
    read_release_origin "$1" "${2:-}"
    _chain_origin=$_rro_origin
    case " ${3:-upstream gap} " in
        *" $_chain_origin "*) ;;
        *) die "the bundle's release origin ($_chain_origin) is not accepted here (accepted: ${3:-upstream gap}) — do not use this bundle for this step" ;;
    esac
    if [ "${2:-}" = unverified ]; then
        check_trusted_pub "$_chain_dir" "$_chain_origin"
        (cd "$_chain_dir" && openssl dgst -sha256 -verify sneakernet-signing.pub -signature SHA256SUMS.sig SHA256SUMS >/dev/null 2>&1) \
            || die "SHA256SUMS signature verification failed for the packed MANIFEST — do not trust this bundle; rerun bootstrap.sh from the signed bundle"
    else
        verify_release_anchor "$_chain_dir" "$_chain_origin"
    fi
    check_manifest_gap_fields "$1" "$_chain_origin"
    VERIFIED_RELEASE_ORIGIN=$_chain_origin
    unset _chain_dir _chain_f _chain_want _chain_have _chain_rc _chain_origin
}

# The release guard's git reads only: pinned to the executing checkout (also
# core.worktree), redirecting GIT_* vars removed; GIT_NO_REPLACE_OBJECTS=1 so
# refs/replace/ cannot substitute an edited commit for the release sha.
_guard_git() {
    env -u GIT_DIR -u GIT_WORK_TREE -u GIT_INDEX_FILE -u GIT_OBJECT_DIRECTORY \
        -u GIT_ALTERNATE_OBJECT_DIRECTORIES -u GIT_COMMON_DIR -u GIT_NAMESPACE \
        -u GIT_CONFIG -u GIT_CONFIG_PARAMETERS -u GIT_CONFIG_COUNT \
        -u GIT_CONFIG_GLOBAL -u GIT_CONFIG_SYSTEM -u GIT_CONFIG_NOSYSTEM \
        GIT_NO_REPLACE_OBJECTS=1 git -C "$REPO_ROOT" --work-tree="$REPO_ROOT" "$@"
}

# A settings folder names its release beside the settings file (docs/deploy.md#settings-folder): one line,
# the release commit. Settings written for one release never run with another. $1 = the verified commit.
check_settings_release() {
    case $_AIRGAP_ENV_FILE in */*) _sr_file=${_AIRGAP_ENV_FILE%/*}/release ;; *) return 0 ;; esac
    { [ -e "$_sr_file" ] || [ -L "$_sr_file" ]; } && [ ! -d "$_sr_file" ] || return 0
    _sr_want=$(tr -d ' \t\r' < "$_sr_file" | grep -v -e '^#' -e '^$') || _sr_want=""
    printf '%s\n' "$_sr_want" | awk 'NR > 1 || !/^[0-9a-f]+$/ || length($0) != 40 { bad = 1 } END { exit bad }' ||
        die "E_SETTINGS_RELEASE: $_sr_file must hold one line, the release commit (40 of 0-9 a-f; the sha: line of MANIFEST.txt)"
    [ "$_sr_want" = "$1" ] ||
        die "E_SETTINGS_RELEASE: $_sr_file names release $_sr_want, but this workspace is release $1. Nothing was changed. Run the command from the workspace of the release the settings name, or commit the new release line"
    unset _sr_file _sr_want
}

# Executing-checkout identity (docs/deploy.md §4): outside dry-run, a verified
# packed MANIFEST, HEAD at its sha and no tracked change, incl. index-flag-hidden
# files (an edited script would run under the release claim). IMAGE_SHA alone
# proves nothing. Dry-run only prints a notice. The connected opt-out (with
# CI_REHEARSAL=1) skips verification only without a MANIFEST; with one, the chain
# (anchor optional), HEAD and tree checks still run.
check_checkout_sha() {
    if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
        echo "Notice: dry-run — checkout not release-verified" >&2; return 0
    fi
    _checkout_mode=verified
    case "${AIRGAP_UNVERIFIED_CHECKOUT:-}" in
        ""|0) ;;
        1)
            [ "${CI_REHEARSAL:-}" = "1" ] || \
                die "AIRGAP_UNVERIFIED_CHECKOUT=1 is refused without CI_REHEARSAL=1 in the process environment — the unverified-checkout opt-out is for connected development and the connected CI and Kind lanes only, never the air gap; run from a verified signed release instead"
            _checkout_mode=unverified ;;
        *) die "AIRGAP_UNVERIFIED_CHECKOUT must be 1 (connected opt-out, with CI_REHEARSAL=1) or unset; refusing to guess" ;;
    esac
    if [ -z "${MANIFEST:-}" ] || [ ! -f "$MANIFEST" ]; then
        if has_bundle_evidence; then
            die "bundle evidence (SHA256SUMS) is present but no packed MANIFEST.txt is readable — rerun bootstrap.sh from the signed bundle to restore dist/MANIFEST.txt; overriding IMAGE_SHA alone never establishes a release"
        fi
        [ "$_checkout_mode" = unverified ] || \
            die "checkout is not a verified signed release (no packed MANIFEST) — run from the checkout that bootstrap.sh creates from the signed bundle, with SNEAKERNET_TRUSTED_PUB set; only a connected developer or CI lane may set AIRGAP_UNVERIFIED_CHECKOUT=1 with CI_REHEARSAL=1 instead"
        echo "Notice: no packed MANIFEST — checkout not release-verified (AIRGAP_UNVERIFIED_CHECKOUT=1, connected rehearsal only)" >&2; return 0
    fi
    check_manifest_chain "$MANIFEST" "$_checkout_mode"
    # Grafts rewrite parents only, never a tree, so they cannot hide a change.
    packed_sha=$(release_fact fact "$MANIFEST" sha) || packed_sha=""
    [ -n "$packed_sha" ] || \
        die "packed MANIFEST names no sha — cannot establish the release; use the signed bundle's MANIFEST.txt"
    checkout_sha=$(_guard_git rev-parse HEAD 2>/dev/null) || checkout_sha=""
    [ -n "$checkout_sha" ] || \
        die "executing checkout identity cannot be resolved (no usable git checkout here) while a packed MANIFEST names a sha — run from the approved bundle checkout; overriding IMAGE_SHA alone never changes which code executes"
    check_settings_release "$packed_sha"
    [ "$checkout_sha" = "$packed_sha" ] || \
        die "executing checkout HEAD does not match the packed MANIFEST sha — run from the approved bundle checkout (git rev-parse HEAD and the MANIFEST sha: line must agree); overriding IMAGE_SHA alone never changes which code executes"
    _diff_rc=0
    _guard_git diff --quiet HEAD -- >/dev/null 2>&1 || _diff_rc=$?
    [ "$_diff_rc" -eq 0 ] || \
        die "executing checkout has tracked changes against the packed MANIFEST sha — restore them (git diff HEAD lists them; operator settings belong in the untracked airgap.env) before running a release"
    # `git diff` trusts the index, which skips assume-unchanged/skip-worktree
    # files: every ls-files -v tag must be "H " (or the index is unreadable: fail).
    _flags=$(_guard_git ls-files -v -- ':/' 2>/dev/null) || \
        die "executing checkout index cannot be read — cannot prove no tracked file is hidden from the change check"
    printf '%s\n' "$_flags" | awk 'NF && substr($0, 1, 2) != "H " { bad=1 } END { exit bad }' || \
        die "executing checkout hides tracked files from change detection (assume-unchanged, skip-worktree or sparse checkout) — clear the flags (git update-index --no-assume-unchanged / --no-skip-worktree; git ls-files -v marks them) before running a release"
    unset _flags
}

# Gap release stage (docs/deploy.md §4, "Gap release stage"): after
# check_checkout_sha, before any cluster/registry write. A gap bundle runs only
# under exactly one process-env declaration (GAP_PROMOTE_IDENTITY, or both
# GAP_REHEARSAL_* vars) or, with none, a byte-exact promotion marker; a
# declaration always wins and the marker is then not read. The marker lets later
# stages and a rollback run undeclared; it is not an attestation (accepted
# exception, lapses if /work write access widens).
_GAP_PROMOTION_MARKER=dist/gap-promotion.txt  # relative to $REPO_ROOT

# $1 = release identity. Prints the marker this promotion writes here, without
# its final newline (the caller adds exactly one).
_gap_promotion_text() {
    _gpt_ws=$(cd -P -- "$REPO_ROOT" && pwd -P) || return 1
    _gpt_ino=$(ls -di -- "$_gpt_ws" | awk 'NR == 1 { print $1 }') || return 1
    case "$_gpt_ino" in ""|*[!0-9]*) return 1 ;; esac
    printf 'gap_promotion: 1\nrelease_identity: %s\nworkspace: %s\nworkspace_inode: %s\nnamespace: %s\ninternal_registry: %s' \
        "$1" "$_gpt_ws" "$_gpt_ino" "${NAMESPACE:-}" "${INTERNAL_REGISTRY:-}"
    unset _gpt_ws _gpt_ino
}

# $1 = marker text. Atomic and idempotent: temp file, rename in the same dir
# (replaces a symlink, never writes through it). Fails when a directory or a
# link to one sits at the path (mv would move the file into it).
_record_gap_promotion() {
    _rgp_path="$REPO_ROOT/$_GAP_PROMOTION_MARKER"
    _rgp_tmp="$_rgp_path.tmp.$$"
    _rgp_rc=0
    [ ! -d "$_rgp_path" ] || { unset _rgp_path _rgp_tmp _rgp_rc; return 1; }
    { mkdir -p "$(dirname -- "$_rgp_path")" &&
        printf '%s\n' "$1" > "$_rgp_tmp" &&
        mv -f "$_rgp_tmp" "$_rgp_path"; } 2>/dev/null || { _rgp_rc=1; rm -f "$_rgp_tmp"; }
    unset _rgp_path _rgp_tmp
    return "$_rgp_rc"
}

# deploy.sh's last step, after rollout: record the promotion this process
# declared (no-op otherwise and in dry-run); text taken when the stage was judged.
record_gap_promotion() {
    [ -n "${_GAP_PROMOTION_DECLARED:-}" ] || return 0
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    if [ -n "${_GAP_PROMOTION_TEXT:-}" ] && _record_gap_promotion "$_GAP_PROMOTION_TEXT"; then
        echo "==> Gap release promotion recorded in $_GAP_PROMOTION_MARKER: later stages from this workspace run without GAP_PROMOTE_IDENTITY while its bundle, path and target stay the same"
    else
        echo "WARNING: the promotion deploy completed, but $_GAP_PROMOTION_MARKER could not be written; later stages from this workspace still need GAP_PROMOTE_IDENTITY" >&2
    fi
}

# $1 = release identity; refuses with the first differing field (or file/format).
_check_gap_promotion_marker() {
    _cgm_path="$REPO_ROOT/$_GAP_PROMOTION_MARKER"
    _cgm_field=file
    if [ -f "$_cgm_path" ] && [ ! -L "$_cgm_path" ]; then
        _cgm_want=$(_gap_promotion_text "$1") ||
            die "cannot check the gap promotion marker: this workspace's physical path or directory inode cannot be read; nothing was changed"
        if printf '%s\n' "$_cgm_want" | cmp -s - "$_cgm_path"; then
            unset _cgm_path _cgm_field _cgm_want
            return 0
        fi
        # The first line that differs names its field; a marker whose lines
        # all match but that is longer or shorter is "format".
        _cgm_field=$(printf '%s\n' "$_cgm_want" | awk '
            NR == FNR { want[FNR] = $0; key[FNR] = substr($0, 1, index($0, ":") - 1); n = FNR; next }
            bad == "" && FNR <= n && $0 != want[FNR] { bad = key[FNR] }
            END { print (bad == "" ? "format" : bad) }' - "$_cgm_path")
    fi
    die "the gap promotion marker ($_GAP_PROMOTION_MARKER) does not hold here ($_cgm_field differs) — it holds only for the workspace, signed bundle and target it was recorded for, so a copied or moved workspace, an edited marker, another bundle or another NAMESPACE or INTERNAL_REGISTRY is refused; declare the stage in the process environment (GAP_PROMOTE_IDENTITY to promote this bundle again, the two GAP_REHEARSAL_* variables to rehearse it); nothing was changed"
}

check_gap_release_stage() {
    if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
        # A present MANIFEST's origin line is read with the real run's rules
        # (read_release_origin); no MANIFEST previews an unpacked checkout.
        _grs_origin=""
        if [ -f "$1" ]; then
            _grs_mode=verified
            if [ "${AIRGAP_UNVERIFIED_CHECKOUT:-}" = 1 ] && [ "${CI_REHEARSAL:-}" = 1 ]; then
                _grs_mode=unverified
            fi
            read_release_origin "$1" "$_grs_mode"
            _grs_origin=$_rro_origin
            unset _grs_mode
        fi
    else
        _grs_origin=${VERIFIED_RELEASE_ORIGIN:-}
    fi
    if [ "$_grs_origin" != gap ]; then
        unset _grs_origin
        return 0
    fi
    _grs_rehearsal="$_GAP_REHEARSAL_INSTALLED_WORKSPACE_PROCESS_ENV$_GAP_REHEARSAL_KUBE_CONTEXT_PROCESS_ENV"
    _grs_identity=$(sha256sum "$(dirname -- "$1")/SHA256SUMS" 2>/dev/null | awk '{print $1}') || _grs_identity=""
    if [ -n "$_GAP_PROMOTE_IDENTITY_PROCESS_ENV" ]; then
        [ -z "$_grs_rehearsal" ] ||
            die "the process environment declares both a rehearsal and a promotion of this gap release — export only GAP_PROMOTE_IDENTITY to promote, or only the two GAP_REHEARSAL_* variables to rehearse; nothing was changed"
        { [ -n "$_grs_identity" ] && [ "$_grs_identity" = "$_GAP_PROMOTE_IDENTITY_PROCESS_ENV" ]; } ||
            die "GAP_PROMOTE_IDENTITY is not this bundle's release identity (the sha256 of its signed SHA256SUMS, as the gap release record states) — promote only the rehearsed bundle; nothing was changed"
        echo "==> Gap release promotion: release identity $_grs_identity (the record must show its rehearsal passed)"
        _GAP_PROMOTION_DECLARED=1
        _GAP_PROMOTION_TEXT=$(_gap_promotion_text "$_grs_identity") || _GAP_PROMOTION_TEXT=""
        unset _grs_origin _grs_rehearsal _grs_identity
        return 0
    fi
    if [ -z "$_grs_rehearsal" ] && { [ -e "$REPO_ROOT/$_GAP_PROMOTION_MARKER" ] || [ -L "$REPO_ROOT/$_GAP_PROMOTION_MARKER" ]; }; then
        [ -n "$_grs_identity" ] ||
            die "this gap release's SHA256SUMS cannot be read, so the gap promotion marker cannot be checked; nothing was changed"
        _check_gap_promotion_marker "$_grs_identity"
        echo "==> Gap release promotion: release identity $_grs_identity (recorded at promotion in $_GAP_PROMOTION_MARKER)"
        unset _grs_origin _grs_rehearsal _grs_identity
        return 0
    fi
    { [ -n "$_GAP_REHEARSAL_INSTALLED_WORKSPACE_PROCESS_ENV" ] && [ -n "$_GAP_REHEARSAL_KUBE_CONTEXT_PROCESS_ENV" ]; } ||
        die "this checkout is a gap release (origin: gap): it runs only as a declared rehearsal or promotion — export GAP_REHEARSAL_INSTALLED_WORKSPACE and GAP_REHEARSAL_KUBE_CONTEXT to rehearse it, or GAP_PROMOTE_IDENTITY to promote it (docs/runbooks/gap-release.md steps 7 and 8); nothing was changed"
    python3 -I "$REPO_ROOT/scripts/gap/release.py" --repo-root "$REPO_ROOT" rehearse-guard \
        --installed-workspace "$_GAP_REHEARSAL_INSTALLED_WORKSPACE_PROCESS_ENV" \
        --kube-context "$_GAP_REHEARSAL_KUBE_CONTEXT_PROCESS_ENV" \
        --candidate-manifest "$1" --namespace "${NAMESPACE:-}" --registry "${INTERNAL_REGISTRY:-}" \
        --kc "${KC:-$(kc)}" --operator-keys "$_OPERATOR_ENV_KEYS $_RETIRED_ENV_KEYS" ||
        die "gap release rehearsal refused (the STOP line above names the reason); nothing was changed"
    unset _grs_origin _grs_rehearsal _grs_identity
}

# Pack-host twin of the checkout guard: fixed messages, no file names.
check_pack_tree_clean() {
    _msg="pack tree is not the clean checked-out commit"
    _rc=0
    git diff --quiet HEAD -- >/dev/null 2>&1 || _rc=$?
    [ "$_rc" -eq 0 ] || die "$_msg: tracked changes (git status lists them) — commit or restore them; the bundle records HEAD, not the working tree"
    _flags=$(git ls-files -v -- ':/' 2>/dev/null) || die "$_msg: the index cannot be read"
    printf '%s\n' "$_flags" | awk 'NF && substr($0, 1, 2) != "H " { bad=1 } END { exit bad }' ||
        die "$_msg: tracked files are hidden from change detection (assume-unchanged, skip-worktree or sparse checkout)"
    unset _msg _rc _flags
}

# oc/kubectl must exist unless previewing (deploy/ingest only; validate and
# load enforce their own tool rules).
require_kc() {
    [ "${AIRGAP_DRYRUN:-0}" = "1" ] || command -v oc >/dev/null 2>&1 || command -v kubectl >/dev/null 2>&1 || die "oc or kubectl is required on the air-gap bastion (or set AIRGAP_DRYRUN=1 to preview)"
}

# Stored Qdrant layout, read before any cluster change (collection name fixed
# by the chart). legacy_layout.py owns the rule and runs in the agent pod (the
# Qdrant image has no Python or HTTP client) via `exec -i`: stdin carries one key
# line (empty = the pod's read-only key), then the program; no key in argv/env/output.
LEGACY_COLLECTION=mainframe_manuals
LAYOUT_RUNBOOK="docs/install_and_ops.md#upgrade-from-a-legacy-flat-collection-issue-1070"
# Upgrade across an extraction-rules change: build first, then deploy (pipeline.sh).
REEMBED_RUNBOOK="docs/install_and_ops.md#upgrade-across-a-rules-change"
# The remedy for a plain collection, or a rollback to its kept copy: the stages
# that migrated it are retired (docs/adr/0021-retire-flat-collection-migration.md).
FLAT_MIGRATION="This release cannot migrate it: the last release with the flat-collection migration (airgap:retire-legacy --stage copy, then --stage retire) is 5bdf0ece; run it from that release's workspace by its runbook, then upgrade from there ($LAYOUT_RUNBOOK)."
# The ingest Job's own deadline (charts/rosetta/templates/ingest-job.yaml
# activeDeadlineSeconds): a launcher that gives up sooner leaves a Job that can
# switch the alias with no deploy behind it. ingest.job_deadline_s of limits.yaml sets both.
INGEST_JOB_DEADLINE_S=${INGEST_JOB_DEADLINE_S:-86400}
# deploy.rollout_wait_s of limits.yaml: the least time the deploy waits for each workload.
ROLLOUT_WAIT_S=${ROLLOUT_WAIT_S:-0}
# at_least_rollout_wait SECONDS: this wait of the release, or the site's when that is longer.
at_least_rollout_wait() {
    if [ "$1" -ge "$ROLLOUT_WAIT_S" ]; then printf '%s' "$1"; else printf '%s' "$ROLLOUT_WAIT_S"; fi
}
LAYOUT_BOOT='import sys;k=sys.stdin.readline().rstrip("\n");s=sys.stdin.read();sys.argv[0]="legacy_layout.py";exec(compile(s,"legacy_layout.py","exec"),{"__name__":"__main__","QDRANT_KEY_FROM_STDIN":k})'
# Vendored Qdrant chart `qdrant.fullname`: the release name when it contains
# "qdrant", else <release>-qdrant; StatefulSet, Service, pods and Secret use it.
qdrant_fullname() {
    case "$QDRANT_RELEASE" in
        *qdrant*) printf '%s' "$QDRANT_RELEASE" ;;
        *) printf '%s-qdrant' "$QDRANT_RELEASE" ;;
    esac
}
# The Qdrant key Secret by presence only, never a value: "" when absent, else "whole keep
# <resourceVersion>", with "-" for a missing key or local.yaml (a chart-form pod that restarts
# without local.yaml runs open), and "-" when it does not say keep.
qdrant_key_secret_state() {
    $KC -n "$NAMESPACE" get secret "$(qdrant_fullname)-apikey" --ignore-not-found -o 'go-template={{$w := "-"}}{{with .data}}{{if and (index . "api-key") (index . "read-only-api-key") (index . "local.yaml")}}{{$w = "whole"}}{{end}}{{end}}{{$k := "-"}}{{with .metadata.annotations}}{{if eq (print (index . "helm.sh/resource-policy")) "keep"}}{{$k = "keep"}}{{end}}{{end}}{{$w}} {{$k}} {{.metadata.resourceVersion}}' 2>/dev/null
}
layout_exec() {
    cat - scripts/airgap/legacy_layout.py |
        $KC -n "$NAMESPACE" exec -i deploy/rag-agent -- python3 -c "$LAYOUT_BOOT" "$@"
}
# $1 = a release name. Prints what records that it was deployed here before (Helm's own Secrets), nothing when nothing does.
recorded_release() {
    $KC -n "$NAMESPACE" get secret -l "owner=helm,name=$1" -o name
}
# Fail closed before any change: a fresh install (no Qdrant StatefulSet) and an
# alias-published, build-bound corpus pass; the d53595e plain collection, an
# unbound publication, a generation without a readable manifest, and anything
# unreadable refuse. A generation built under other extraction rules or embedding settings is not
# refused here (validate must still pass for the re-embed): it sets
# STORED_RULES_CHANGED=1 and LIVE_GENERATION, and the caller decides
# (refuse_rules_change). Client text is not echoed.
check_stored_layout() {
    STORED_RULES_CHANGED=0
    LIVE_GENERATION=""
    FORWARD_GENERATIONS=""
    STORED_EMBEDDING_CHANGED=""
    if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
        echo "==> [dryrun] stored Qdrant layout check skipped (reads the cluster)"
        return 0
    fi
    _sts=$($KC -n "$NAMESPACE" get "statefulset/$(qdrant_fullname)" --ignore-not-found -o name 2>/dev/null) ||
        die "E_LAYOUT_UNVERIFIED: cannot verify the stored Qdrant layout: statefulset/$(qdrant_fullname) in namespace $NAMESPACE is unreadable. Nothing was changed."
    if [ -z "$_sts" ]; then
        # Fresh only when no Helm release exists either (as in the volume-size
        # check): a release without its StatefulSet refuses.
        _rel=$(recorded_release "$QDRANT_RELEASE" 2>/dev/null) ||
            die "E_LAYOUT_UNVERIFIED: cannot verify the stored Qdrant layout: the Helm release records in namespace $NAMESPACE are unreadable. Nothing was changed."
        [ -z "$_rel" ] ||
            die "E_LAYOUT_UNVERIFIED: the Qdrant release exists but its StatefulSet was not found; cannot verify the stored layout. Nothing was changed."
        echo "==> Stored layout: no Qdrant release $QDRANT_RELEASE yet (fresh install)"
        unset _sts _rel
        return 0
    fi
    _rules=$(release_rules_version 2>/dev/null) || _rules=""  # preflight.sh
    printf '%s\n' "$_rules" | grep -Eqx '[0-9a-f]{16}' ||
        die "E_LAYOUT_UNVERIFIED: cannot read this release's extraction-rules version from src/rosetta/ingest/rules_version.py in this checkout. Nothing was changed."
    _check=$(printf '\n' | layout_exec check --collection "$LEGACY_COLLECTION" --rules "$_rules" "--embed-model=${EMBED_MODEL:-}" \
        "--embed-revision=${EMBED_MODEL_REVISION:-}" "--dense-dim=${DENSE_DIM:-}" 2>/dev/null) || _check=""
    _layout=$(printf '%s\n' "$_check" | sed -n 's/^LAYOUT //p' | tail -n 1)
    case "$_layout" in
        empty) echo "==> Stored layout: no corpus collection yet" ;;
        ok) echo "==> Stored layout: $LEGACY_COLLECTION is an alias with a build-bound publication" ;;
        rules_changed|embedding_changed)
            LIVE_GENERATION=$(printf '%s\n' "$_check" | sed -n 's/^LIVE \([A-Za-z0-9_][A-Za-z0-9_.-]*\) [0-9a-f]*$/\1/p' | tail -n 1)
            [ -n "$LIVE_GENERATION" ] ||
                die "E_LAYOUT_UNVERIFIED: cannot verify the stored Qdrant layout: the live generation was not named. Nothing was changed. See $REEMBED_RUNBOOK."
            FORWARD_GENERATIONS=$(printf '%s\n' "$_check" | sed -n 's/^FORWARD \([A-Za-z0-9_][A-Za-z0-9_.-]*\)$/\1/p' | tr '\n' ' ' | sed 's/ *$//')
            STORED_RULES_CHANGED=1
            STORED_EMBEDDING_CHANGED=$(printf '%s\n' "$_check" | sed -n 's/^CHANGED \([A-Z_]*\)$/\1/p' | tr '\n' ' ' | sed 's/ *$//; s/ /, /g')
            if [ "$_layout" = embedding_changed ]; then
                echo "==> Stored layout: $LEGACY_COLLECTION is an alias with a build-bound publication, built with another value of $STORED_EMBEDDING_CHANGED: this release's agent refuses it. airgap:deploy refuses and names the two ways on ($REEMBED_RUNBOOK)"
            elif [ -n "$FORWARD_GENERATIONS" ]; then
                echo "==> Stored layout: $LEGACY_COLLECTION is an alias with a build-bound publication, built under other extraction rules than this release's ($_rules): this release's agent refuses it. This release's generations that served before are kept ($FORWARD_GENERATIONS): point the alias forward to one, with nothing embedded; airgap:deploy and airgap:pipeline refuse and build nothing until then ($REEMBED_RUNBOOK)"
            else
                echo "==> Stored layout: $LEGACY_COLLECTION is an alias with a build-bound publication, built under other extraction rules than this release's ($_rules): this release's agent refuses it until the new generation is built. airgap:pipeline builds it before the deploy when INGEST_REINGEST=true; airgap:deploy alone refuses ($REEMBED_RUNBOOK)"
            fi ;;
        no_contract)
            die "E_NO_CONTRACT: alias $LEGACY_COLLECTION points at a generation without a readable representation manifest, which no agent serves. Nothing was changed. See $REEMBED_RUNBOOK." ;;
        flat_legacy)
            die "E_LEGACY_COLLECTION: $LEGACY_COLLECTION is a plain collection without an alias (the layout of release d53595e), which this release cannot serve or ingest. Nothing was changed. $FLAT_MIGRATION" ;;
        rolled_back)
            die "E_ROLLED_BACK: alias $LEGACY_COLLECTION points at the kept d53595e copy (a rollback is in place). Nothing was changed. $FLAT_MIGRATION" ;;
        unbound_alias)
            die "E_UNBOUND_PUBLICATION: alias $LEGACY_COLLECTION points at a publication without a build binding, which this release refuses. Nothing was changed. See $LAYOUT_RUNBOOK." ;;
        *)
            die "E_LAYOUT_UNVERIFIED: cannot verify the stored Qdrant layout: Qdrant $QDRANT_RELEASE exists but no running rag-agent pod could read it. Nothing was changed. See $LAYOUT_RUNBOOK." ;;
    esac
    unset _sts _layout _rules _check
}

# Deploy's answer to STORED_RULES_CHANGED, before any cluster change: this
# release's agent would refuse the live generation and the rollout would stall
# while the earlier release's pods keep answering. After going back, when this
# release's own published generations are kept (FORWARD_GENERATIONS), the
# refusal names the forward re-point and records nothing, so pipeline.sh stops
# with it and builds nothing. Otherwise it records the live generation in
# $1/stored-rules-changed for pipeline.sh, which then builds first and, when it can
# (ROSETTA_BUILD_FIRST=1), has this said as a step of its plan and not as a failure.
refuse_rules_change() {
    rm -f "$1/stored-rules-changed"
    [ "${STORED_RULES_CHANGED:-0}" = "1" ] || return 0
    case "${FORWARD_GENERATIONS:-}" in
        "") ;;
        *" "*)
            die "E_RULES_CHANGED: the live generation $LIVE_GENERATION was built under other extraction rules, which this release's agent refuses, so this deploy would stall at its rollout. Nothing was changed. Generations of this release served before and are kept: $FORWARD_GENERATIONS. Point the alias forward to the one to serve (sh scripts/airgap/generations.sh list lists them; DENSE_QUANTIZATION must then name the chosen one's form), with nothing embedded: sh scripts/airgap/retire_legacy.sh --rollback --confirm $LEGACY_COLLECTION --to <generation>, then run sh scripts/tools/run-task.sh airgap:deploy again. Remove INGEST_REINGEST from airgap.env if it is still set: an ingest with it while this generation is not live re-embeds the whole corpus into another generation ($REEMBED_RUNBOOK)." ;;
        *)
            die "E_RULES_CHANGED: the live generation $LIVE_GENERATION was built under other extraction rules, which this release's agent refuses, so this deploy would stall at its rollout. Nothing was changed. This release's generation $FORWARD_GENERATIONS served before and is kept: point the alias forward to it, with nothing embedded: sh scripts/airgap/retire_legacy.sh --rollback --confirm $LEGACY_COLLECTION --to $FORWARD_GENERATIONS, then run sh scripts/tools/run-task.sh airgap:deploy again. Remove INGEST_REINGEST from airgap.env if it is still set: an ingest with it while this generation is not live re-embeds the whole corpus into a third generation ($REEMBED_RUNBOOK)." ;;
    esac
    printf '%s\n' "$LIVE_GENERATION" > "$1/stored-rules-changed"
    if [ "${ROSETTA_BUILD_FIRST:-0}" = 1 ]; then # pipeline.sh, which goes on with the ingest
        _why="under other extraction rules"
        [ -z "$STORED_EMBEDDING_CHANGED" ] || _why="with another value of $STORED_EMBEDDING_CHANGED than airgap.env has"
        echo "==> Not deployed yet, as planned: the live generation $LIVE_GENERATION was built $_why, which this release's agent refuses. Nothing was changed. The pipeline runs the ingest stage first; the current release keeps answering."
        exit 1
    fi
    [ -z "$STORED_EMBEDDING_CHANGED" ] ||
        die "E_EMBEDDING_CHANGED: the live generation $LIVE_GENERATION was built with another value of $STORED_EMBEDDING_CHANGED than airgap.env has, and this release's agent refuses it, so this deploy would stall at its rollout. Nothing was changed. If the change is not meant, correct $STORED_EMBEDDING_CHANGED. If it is, the whole corpus is embedded again, while the current release keeps answering: set INGEST_REINGEST=true, CORPUS_PVC and INGEST_TIMEOUT=$INGEST_JOB_DEADLINE_S in airgap.env, then run sh scripts/tools/run-task.sh airgap:pipeline ($REEMBED_RUNBOOK)."
    die "E_RULES_CHANGED: the live generation $LIVE_GENERATION was built under other extraction rules, which this release's agent refuses, so this deploy would stall at its rollout. Nothing was changed. Build the new generation first while the current release keeps answering: set INGEST_REINGEST=true, CORPUS_PVC and INGEST_TIMEOUT=$INGEST_JOB_DEADLINE_S in airgap.env, then run sh scripts/tools/run-task.sh airgap:pipeline ($REEMBED_RUNBOOK)."
}

fail_on_placeholders() {
    if grep -Eq "__[A-Z][A-Z0-9_]*__" "$1"; then
        die "unsubstituted placeholder left in rendered $2 manifest (check airgap.env)"
    fi
}

# The serving agent is read-only: its QDRANT_API_KEY must reference
# `read-only-api-key`, never `api-key`. $1 = rendered manifest, $2 = label.
check_agent_qdrant_key() {
    _qdrant_block=$(grep -A8 -- "- name: QDRANT_API_KEY" "$1" || true)
    if ! printf '%s\n' "$_qdrant_block" | grep -Eq '^[[:space:]]*key: read-only-api-key$'; then
        unset _qdrant_block
        die "rendered $2 manifest must wire QDRANT_API_KEY to secretKeyRef key read-only-api-key (issue #366)"
    fi
    if printf '%s\n' "$_qdrant_block" | grep -Eq '^[[:space:]]*key: api-key$'; then
        unset _qdrant_block
        die "rendered $2 manifest wires QDRANT_API_KEY to the full-access key (issue #366: serving must use read-only-api-key)"
    fi
    unset _qdrant_block
}

# Ingestion owns corpus mutation: the ingest Job must keep the full-access
# `api-key`. $1 = file, $2 = label.
check_ingest_qdrant_key() {
    _qdrant_block=$(grep -A8 -- "- name: QDRANT_API_KEY" "$1" || true)
    if ! printf '%s\n' "$_qdrant_block" | grep -Eq '^[[:space:]]*key: api-key$'; then
        unset _qdrant_block
        die "rendered $2 manifest must wire QDRANT_API_KEY to secretKeyRef key api-key (ingest owns corpus mutation)"
    fi
    if printf '%s\n' "$_qdrant_block" | grep -Eq '^[[:space:]]*key: read-only-api-key$'; then
        unset _qdrant_block
        die "rendered $2 manifest wires a read-only Qdrant key into the ingest path (issue #366: ingest must keep api-key)"
    fi
    unset _qdrant_block
}

# Third-party pin from images.txt (digest when recorded). $1 = needle. pack.sh and
# the Open WebUI pin checks.
pin_from_images_txt() {
    _pin_needle=$1
    _pin_ref=""
    _pin_digest=""
    while IFS= read -r line; do
        case "$line" in
            \#*|"") continue ;;
            *"$_pin_needle"*)
                _pin_ref=$(echo "$line" | awk '{print $1}')
                _pin_d=$(echo "$line" | awk '{print $2}')
                [ "$_pin_d" != "sha256:PENDING" ] && _pin_digest=$_pin_d
                break
                ;;
        esac
    done < images.txt
    [ -n "$_pin_ref" ] || die "no $_pin_needle image pin found in images.txt"
    if [ -n "$_pin_digest" ]; then
        # Digest-only: skopeo and docker builds reject tag+digest.
        _pin_leaf=${_pin_ref##*/}
        case "$_pin_leaf" in
            *:* ) _pin_ref="${_pin_ref%:*}@${_pin_digest}" ;;
            * ) _pin_ref="${_pin_ref}@${_pin_digest}" ;;
        esac
    fi
    echo "$_pin_ref"
}

# True (0) only when images.txt records a real digest for the needle; the
# documented sha256:PENDING placeholder must never be treated as pinned.
pin_recorded() {
    _pin_needle=$1
    while IFS= read -r line; do
        case "$line" in
            \#*|"") continue ;;
            *"$_pin_needle"*)
                _pin_d=$(echo "$line" | awk '{print $2}')
                case "$_pin_d" in
                    ""|sha256:PENDING) return 1 ;;
                    *) return 0 ;;
                esac
                ;;
        esac
    done < images.txt
    return 1
}

# Optional strict anchor: when any is configured, the bundled pub must equal
# its MANIFEST origin's anchor byte for byte; else TOFU (binds the members,
# cannot prove the signer). $1 = artifact dir; $2 = origin, else read here
# (missing = upstream; check_checkout_sha refuses that later outside the connected opt-out). bootstrap.sh
# keeps an inline twin: it verifies before any clone exists.
check_trusted_pub() {
    _tp_any=""
    for _tp_pair in $RELEASE_TRUST_ANCHOR_VARS; do
        eval "_tp_any=\${_tp_any}\${${_tp_pair#*:}:-}"
    done
    if [ -n "$_tp_any" ]; then
        _tp_origin=${2:-}
        if [ -z "$_tp_origin" ]; then
            _tp_rc=0
            _tp_origin=$(manifest_origin "$1/MANIFEST.txt") || _tp_rc=$?
            case "$_tp_rc" in
                0) ;;
                1) _tp_origin=upstream ;;
                *) die "packed MANIFEST declares its release origin more than once or with an unknown value — exactly one line, origin: upstream or origin: gap, is accepted; use the signed bundle's MANIFEST.txt" ;;
            esac
        fi
        _pin_bundle_key "$1" "$_tp_origin" >/dev/null || exit 1
    fi
    unset _tp_any _tp_pair _tp_origin _tp_rc
}

# Run a command, or only print it under AIRGAP_DRYRUN=1.
run() {
    if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
        echo "[dryrun] $*"
    else
        "$@"
    fi
}

next_step() {
    echo ""
    echo "Next: $*"
}

check_gateway_ca() {
    [ -n "${GATEWAY_CA_CONFIGMAP:-}" ] || return 0
    check_secret_name "$GATEWAY_CA_CONFIGMAP" GATEWAY_CA_CONFIGMAP
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _ca_bundle="$("$KC" -n "$NAMESPACE" get configmap "$GATEWAY_CA_CONFIGMAP" \
        -o 'jsonpath={.data.ca-bundle\.crt}')" || die "gateway CA ConfigMap is unavailable"
    [ -n "$_ca_bundle" ] || die "gateway CA ConfigMap must contain nonempty ca-bundle.crt"
    unset _ca_bundle
}

# Who may read which manuals (docs/deploy.md#manual-access): AIRGAP_MANUAL_ACCESS is the checked file as one line of JSON, or empty
# without the key. A file that would not count is refused: nobody would see that everybody reads everything.
resolve_manual_access() {
    AIRGAP_MANUAL_ACCESS=""
    case $_AIRGAP_ENV_FILE in */*) _beside=${_AIRGAP_ENV_FILE%/*}/ ;; *) _beside="" ;; esac
    case "${MANUAL_ACCESS_FILE:-}" in
        "") { [ ! -e "${_beside}manual-access.yaml" ] && [ ! -L "${_beside}manual-access.yaml" ]; } ||
            die "manual-access.yaml is beside the operator file but MANUAL_ACCESS_FILE is not set, so every user would read every document: set MANUAL_ACCESS_FILE=manual-access.yaml in the operator file, or move the file away" ;;
        *[!A-Za-z0-9._-]*) _beside="" ;;
        manual-access*.yaml) AIRGAP_MANUAL_ACCESS=$(python3 -I -B src/rosetta/manual_access_file.py "$_beside$MANUAL_ACCESS_FILE") || exit 1 ;;
        *) ;;
    esac
    [ -z "${MANUAL_ACCESS_FILE:-}" ] || [ -n "$AIRGAP_MANUAL_ACCESS" ] ||
        die "MANUAL_ACCESS_FILE must be the name of a manual-access*.yaml file beside the operator file, not a path"
    unset _beside
}

# That limit ends only on purpose. Refuses when the running agent or its worker of goals has one and these settings have none: with a
# lost key nobody would see what opens. $1 = what would happen; $2 = a file with the running objects, else this asks the cluster.
refuse_lost_manual_access() {
    [ -z "${MANUAL_ACCESS_FILE:-}" ] && [ "$MANUAL_ACCESS_OFF_CONFIRMED" != true ] || return 0
    if [ -n "${2:-}" ]; then _ma_runs=$(cat "$2"); else
        _ma_runs=$($KC -n "$NAMESPACE" get deployment/rag-agent deployment/rag-goals --ignore-not-found -o json 2>/dev/null)
    fi || die "E_MANUAL_ACCESS_UNREADABLE: cannot read whether the running agent limits who may read which manuals, and these settings have no MANUAL_ACCESS_FILE. Nothing was changed. Run the command again when deployment/rag-agent in namespace $NAMESPACE can be read"
    ! printf '%s\n' "$_ma_runs" | grep -Eq '"name": *"MANUAL_ACCESS"' ||
        die "E_MANUAL_ACCESS_OFF: the running agent limits who may read which manuals, and these settings have no MANUAL_ACCESS_FILE: $1. Nothing was changed. Set the key again, or, if that is meant, run this command once with MANUAL_ACCESS_OFF_CONFIRMED=true before it (docs/deploy.md#manual-access-off)"
    unset _ma_runs
}

# What the serving index and Open WebUI have beside that file (docs/deploy.md#manual-access-table); $1 = a label, whose
# documents are then listed by name. Read only, and nothing while the key is unset.
show_manual_access() {
    [ -n "${MANUAL_ACCESS_FILE:-}" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    resolve_manual_access
    _ma_rc=0
    _ma_said=$(printf '\n' | layout_exec labels --collection "$LEGACY_COLLECTION" ${1:+"--label=$1"} 2>&1) || _ma_rc=$?
    [ "$_ma_rc" -ne 4 ] || die "$(printf '%s\n' "$_ma_said" | sed -n 's/^FAIL: //p')"
    _ma_groups=$($KC -n "$NAMESPACE" exec deploy/rag-openwebui -c openwebui -- python3 -I -c '
import json, sqlite3
db = sqlite3.connect("file:/app/backend/data/webui.db?mode=ro", uri=True, timeout=10)
print("GROUPS", json.dumps([name for (name,) in db.execute("SELECT name FROM \"group\"")]))' 2>/dev/null) || _ma_groups=""
    printf '%s\n%s\n' "$_ma_said" "$_ma_groups" | python3 -I -B scripts/airgap/manual_access_table.py "$AIRGAP_MANUAL_ACCESS" || exit 1
    unset _ma_rc _ma_said _ma_groups
}

# One generated-values boundary (deploy, ingest, generations): the mapper reads only
# declared non-secret inputs; nothing is shell-templated into Kubernetes YAML.
map_app_values() {
    command -v python3 >/dev/null 2>&1 || die "python3 is required for Helm release values"
    command -v helm >/dev/null 2>&1 || die "helm is required on the air-gap bastion"
    _helm_version=$(helm version --short) || die "cannot determine Helm version"
    case "$_helm_version" in
        v4.*) ;;
        *) die "Helm 4 is required; use the checksum-pinned 4.3.0 client" ;;
    esac
    export_operator_env
    export OTEL_ENDPOINT_RESOLVED OTEL_TRACING_ENABLED ROUTE_DESTINATION_CA_FILE
    if [ -n "${GATEWAY_API_KEY_SECRET:-}" ]; then
        echo "==> Gateway keys wired via Secret references"
    else
        echo "==> Gateway keys off: keyless model endpoints"
    fi
    # The site map (docs/deploy.md#site-map): checked and turned into one line of JSON here, only for
    # the release values of deploy and validate. The ingest and generations renders hold no agent.
    AIRGAP_SITE_MAP=""
    case " $* " in *" --without-ingest-job "*) _agent_render=1 ;; *) _agent_render="" ;; esac
    if [ -n "${SITE_MAP_FILE:-}" ] && [ -n "$_agent_render" ]; then
        case $SITE_MAP_FILE in
            *[!A-Za-z0-9._-]*) _site_map="" ;;
            site-map*.yaml) _site_map=$SITE_MAP_FILE ;;
            *) _site_map="" ;;
        esac
        [ -n "$_site_map" ] ||
            die "SITE_MAP_FILE must be the name of a site-map*.yaml file beside the operator file, not a path"
        case $_AIRGAP_ENV_FILE in */*) _site_map=${_AIRGAP_ENV_FILE%/*}/$_site_map ;; esac
        AIRGAP_SITE_MAP=$(python3 -I -B src/rosetta/site_map.py "$_site_map") || exit 1
        unset _site_map
    fi
    # The decompiler's profile (docs/deploy.md#decompiler), by its digest among the files beside the operator file.
    AIRGAP_DECOMPILER_PROFILE=""
    if [ -n "${DECOMPILER_PROFILE:-}" ] && [ -n "$_agent_render" ] && [ "$(bool_flag DECOMPILER_ENABLED false)" = "true" ]; then
        case $_AIRGAP_ENV_FILE in */*) _beside=${_AIRGAP_ENV_FILE%/*} ;; *) _beside=. ;; esac
        AIRGAP_DECOMPILER_PROFILE=$(python3 -I -B src/rosetta/decompiler/profile.py "$DECOMPILER_PROFILE" "$_beside") ||
            die "DECOMPILER_PROFILE: no file decompiler-profile*.json beside the operator file can be used (docs/deploy.md#decompiler)"
        unset _beside
    fi
    AIRGAP_MANUAL_ACCESS=""
    [ -z "$_agent_render" ] || resolve_manual_access
    unset _agent_render
    export AIRGAP_SITE_MAP AIRGAP_MANUAL_ACCESS AIRGAP_DECOMPILER_PROFILE
    python3 -I -B scripts/airgap/map_values.py "$@"
}

# Check required referenced keys without emitting their values. Selected
# manifests reference all per-container keys, including dormant model legs.
require_secret_keys() {
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _secret_name=$1
    shift
    [ -n "$_secret_name" ] || return 0
    for _secret_key in "$@"; do
        _key_present=$($KC -n "$NAMESPACE" get secret "$_secret_name" \
            -o "go-template={{if index .data \"$_secret_key\"}}present{{end}}") || die "required Secret cannot be read"
        [ "$_key_present" = present ] || die "required Secret key is missing or empty: $_secret_key"
    done
}

# Shared-key deployments reference one data key from every model leg;
# otherwise each leg's own key, dormant legs included.
require_gateway_secret_keys() {
    if [ -n "${GATEWAY_API_KEY_SECRET_KEY:-}" ]; then
        require_secret_keys "${GATEWAY_API_KEY_SECRET:-}" "$GATEWAY_API_KEY_SECRET_KEY"
    else
        require_secret_keys "${GATEWAY_API_KEY_SECRET:-}" "$@"
    fi
}

# Agent ingress NetworkPolicy, default ON (allow-list: model_config.ACCESS_CHECKS).
resolve_network_policy() {
    AGENT_NETWORK_POLICY=$(bool_flag AGENT_NETWORK_POLICY true)
    export AGENT_NETWORK_POLICY
}

describe_network_policy() {
    if [ "$AGENT_NETWORK_POLICY" = "true" ]; then
        printf '%s' "rag-agent-ingress: agent HTTP 8080 only from this namespace, monitoring (METRICS_ENABLED) and AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES (${AGENT_NETWORK_POLICY_ALLOWED_NAMESPACES:-none})"
    else
        printf '%s' "off (AGENT_NETWORK_POLICY=false): agent HTTP 8080 is reachable from every namespace unless the site restricts it"
    fi
}

# The Qdrant pods' policy follows the same switch (docs/deploy.md#qdrant-networkpolicy).
describe_qdrant_policy() {
    if [ "$AGENT_NETWORK_POLICY" = "true" ]; then
        printf '%s' "rag-qdrant-ingress: Qdrant 6333 and 6334 only from the agent, ingest, generations and (while on) site evaluation pods of this namespace, 6335 only between Qdrant peers"
    else
        printf '%s' "off (AGENT_NETWORK_POLICY=false): the Qdrant ports, the peer port without a key included, are reachable from every namespace unless the site restricts them"
    fi
}

# Answer-feedback service (ADR-0005), default OFF; model_config.ACCESS_CHECKS
# validate the rest before mutation. Only the Secret's key is checked, never its value.
resolve_feedback() {
    FEEDBACK_ENABLED=$(bool_flag FEEDBACK_ENABLED false)
    export FEEDBACK_ENABLED
    [ "$FEEDBACK_ENABLED" != "true" ] || check_secret_name "${FEEDBACK_SECRET:-}" FEEDBACK_SECRET
}

describe_feedback() {
    if [ "$FEEDBACK_ENABLED" = "true" ]; then
        _fb_peers="agent pods only"
        [ "${METRICS_ENABLED:-false}" != "true" ] || _fb_peers="agent pods and platform monitoring only"
        [ "${OTEL_COLLECTOR:-0}" != "1" ] || _fb_peers="agent pods, the metrics collector and platform monitoring only"
        printf '%s' "on: StatefulSet rag-feedback (1 replica), kept RWO claim rag-feedback-data (${FEEDBACK_STORAGE_SIZE:-10Gi}), retention ${FEEDBACK_RETENTION_DAYS:-180} days, token from Secret ${FEEDBACK_SECRET} (key service-token), reached by $_fb_peers (rag-feedback-ingress)"
        unset _fb_peers
    else
        printf '%s' "off (FEEDBACK_ENABLED=false); a retained rag-feedback-data claim is not purged while off"
    fi
}

# Open WebUI (ADR-0007), default ON (ADR-0008); map_values.py validates the
# rest before mutation. This only selects the stages and the Secret name.
resolve_openwebui() {
    OPENWEBUI_ENABLED=$(bool_flag OPENWEBUI_ENABLED true)
    export OPENWEBUI_ENABLED
    [ "$OPENWEBUI_ENABLED" != "true" ] || check_secret_name "${OPENWEBUI_SECRET:-}" OPENWEBUI_SECRET
}

describe_openwebui() {
    if [ "$OPENWEBUI_ENABLED" = "true" ]; then
        printf '%s' "on: Deployment rag-openwebui (1 replica), Route rag-openwebui on ${OPENWEBUI_HOST:-?} (OIDC sign-in, reencrypt), kept RWO claim rag-openwebui-data, chat retention ${OPENWEBUI_RETENTION_DAYS:-30} days (chat-purge sidecar), Secret ${OPENWEBUI_SECRET}; egress only to the agent, DNS and OPENWEBUI_IDP_EGRESS_CIDRS"
    else
        printf '%s' "off (OPENWEBUI_ENABLED=false); a retained rag-openwebui-data claim keeps its chats and is not purged while off"
    fi
}

# Splunk gateway (ADR-0015), default OFF; model_config.team_tools_config
# validates the rest before mutation. SPLUNK_GATEWAY_ENABLED=false is the
# rollback: the release prunes the gateway's objects (none holds data).
resolve_splunk_gateway() {
    SPLUNK_GATEWAY_ENABLED=$(bool_flag SPLUNK_GATEWAY_ENABLED false)
    export SPLUNK_GATEWAY_ENABLED
    [ "$SPLUNK_GATEWAY_ENABLED" = "true" ] || return 0
    check_secret_name "${SPLUNK_GATEWAY_SECRET:-}" SPLUNK_GATEWAY_SECRET
}

describe_splunk_gateway() {
    if [ "$SPLUNK_GATEWAY_ENABLED" = "true" ]; then
        printf '%s' "on: Deployment rag-splunk-gateway (1 replica, agent image), Secret ${SPLUNK_GATEWAY_SECRET:-?}; only the agent calls it, for the groups in SPLUNK_TOOL_GROUPS; egress only to DNS and SPLUNK_EGRESS_CIDRS"
    else
        printf '%s' "off (SPLUNK_GATEWAY_ENABLED=false)"
    fi
}

# Gateway Secrets, before mutation: key presence.
require_splunk_gateway_secrets() {
    [ "${SPLUNK_GATEWAY_ENABLED:-false}" = "true" ] || return 0
    require_secret_keys "${SPLUNK_GATEWAY_SECRET:-}" splunk-mcp-token
}

# GitLab gateway (ADR-0014), default OFF, beside the Splunk gateway;
# model_config.team_tools_config validates the rest before mutation. GITLAB_GATEWAY_ENABLED=false is the rollback: the release prunes the
# gateway's objects (none holds data).
resolve_gitlab_gateway() {
    GITLAB_GATEWAY_ENABLED=$(bool_flag GITLAB_GATEWAY_ENABLED false)
    export GITLAB_GATEWAY_ENABLED
    [ "$GITLAB_GATEWAY_ENABLED" = "true" ] || return 0
    check_secret_name "${GITLAB_GATEWAY_SECRET:-}" GITLAB_GATEWAY_SECRET
}

describe_gitlab_gateway() {
    if [ "$GITLAB_GATEWAY_ENABLED" = "true" ]; then
        printf '%s' "on: Deployment rag-gitlab-gateway (1 replica, agent image), Secret ${GITLAB_GATEWAY_SECRET:-?}; only the agent calls it, for the groups in GITLAB_TOOL_GROUPS; egress only to DNS and GITLAB_GATEWAY_EGRESS_CIDRS"
    else
        printf '%s' "off (GITLAB_GATEWAY_ENABLED=false)"
    fi
}

require_gitlab_gateway_secrets() {
    [ "${GITLAB_GATEWAY_ENABLED:-false}" = "true" ] || return 0
    require_secret_keys "${GITLAB_GATEWAY_SECRET:-}" gitlab-token
}

# Read-only z/OS dataset reads via the FTP bridge (ADR-0012), default OFF;
# model_config.zos_read_config validates the rest before mutation.
# ZOS_READ_ENABLED=false is the rollback: the release prunes the bridge's objects.
resolve_zos_read() {
    ZOS_READ_ENABLED=$(bool_flag ZOS_READ_ENABLED false)
    DECOMPILER_ENABLED=$(bool_flag DECOMPILER_ENABLED false)
    export ZOS_READ_ENABLED DECOMPILER_ENABLED
    [ "$ZOS_READ_ENABLED" = "true" ] || return 0
    check_secret_name "${ZOS_READ_SECRET:-}" ZOS_READ_SECRET
    check_secret_name "${ZOS_READ_AUDIT_SECRET:-}" ZOS_READ_AUDIT_SECRET
    check_secret_name "${ZOS_BRIDGE_TOKEN_SECRET:-}" ZOS_BRIDGE_TOKEN_SECRET
    check_secret_name "${ZOS_READ_PIPE_SECRET:-}" ZOS_READ_PIPE_SECRET
    check_secret_name "${DECOMPILER_SECRET:-}" DECOMPILER_SECRET
}

# What is said of the decompiler (docs/deploy.md#decompiler) behind the z/OS reads that it belongs to; nothing while off.
describe_decompiler() {
    [ "$DECOMPILER_ENABLED" = "true" ] || return 0
    printf '%s' ". C OF PROGRAMS: Deployment rag-decompiler (1 replica, up to ${DECOMPILER_MEMORY_LIMIT:-3Gi}), Secret ${DECOMPILER_SECRET:-?}, profile ${DECOMPILER_PROFILE:-of the image}; reached only from the connectors, reaches nothing"
}

# A misspelt z/OS key (ZOS_READ_DRYRUN) would keep its default and could turn a
# dry run live: any non-operator ZOS_* name in airgap.env, or ZOS_READ_*/ZOS_FTP_*/
# ZOS_BRIDGE_* in the environment, refuses, reads on or off. Names only.
refuse_unknown_zos_keys() {
    _uz_out=$(python3 -I - "$_AIRGAP_ENV_FILE_KEYS" "$_OPERATOR_ENV_KEYS $_RETIRED_ENV_KEYS" <<'PY'
import difflib, os, sys
known = set(sys.argv[2].split())
names = {k for k in os.environ if k.startswith(("ZOS_READ_", "ZOS_FTP_", "ZOS_BRIDGE_"))}
names |= {k for k in sys.argv[1].split() if k.startswith("ZOS_")}
bad = sorted(names - known)
for name in bad:
    hint = difflib.get_close_matches(name, sorted(k for k in known if k.startswith("ZOS_")), n=1, cutoff=0.6)
    print(f"unknown key {name}" + (f" (did you mean {hint[0]}?)" if hint else ""))
sys.exit(1 if bad else 0)
PY
) || die "E_ZOS_UNKNOWN_KEY: $(printf '%s' "$_uz_out" | tr '\n' ';' | sed 's/;$//'): z/OS read keys must be exact, so a typo never leaves a dry run or a guard at its default (see airgap.env.example)"
    unset _uz_out
}

describe_zos_read() {
    if [ "$ZOS_READ_ENABLED" = "true" ]; then
        _zr_dry=""
        [ "$(bool_flag ZOS_READ_DRY_RUN false)" != "true" ] || _zr_dry=", DRY RUN (the agent plans reads, never calls)"
        if [ -n "${AIRGAP_SYSTEMS:-}" ]; then
            printf '%s' "on: one Deployment for each connector of $ZOS_SYSTEMS_FILE (1 replica each, agent image), tools ${ZOS_READ_ENABLED_TOOLS:-dataset_read}$_zr_dry; each permitted to its own groups, reached only from agent pods, with egress only to DNS and its own system; the z/OS security product alone decides what each z/OS user reads"
            describe_decompiler
            unset _zr_dry
            return 0
        fi
        printf '%s' "on: Deployment rag-mcp-ftp (1 replica, agent image), ${ZOS_FTP_TRANSPORT_MODE:-?} transport, tools ${ZOS_READ_ENABLED_TOOLS:-dataset_read}, Secret ${ZOS_READ_SECRET:-?}$_zr_dry; permitted to the groups in ZOS_TOOL_GROUPS; reached only from agent pods; egress only to DNS and ZOS_FTP_HOST_IP on ZOS_FTP_PORT and ZOS_FTP_PASSIVE_PORTS"
        # Which case is in force for each kind of name (docs/deploy.md#zos-no-lists); blanks around
        # the word are ignored, as the mapper ignores them.
        if [ "$(printf '%s' "${ZOS_READ_DATASET_ALLOWLIST:-}" | tr -d ' \t\r\n')" = security-product ]; then
            printf '%s' ". DATA SETS: no list, the z/OS security product alone decides what the z/OS user reads"
        else
            printf '%s' ". Data sets: only the names in ZOS_READ_DATASET_ALLOWLIST and ZOS_READ_LIBRARY_ALLOWLIST"
        fi
        case ",$(printf '%s' "${ZOS_READ_ENABLED_TOOLS:-dataset_read}" | tr '\n' ',' | tr -d ' \t\r')," in
            *,job_status,*|*,jes_spool_read,*)
                if [ "$(printf '%s' "${ZOS_READ_JES_JOBNAME_PREFIXES:-}" | tr -d ' \t\r\n')" = security-product ]; then
                    printf '%s' ". JOBS: no list, the z/OS security product alone decides which job output the z/OS user reads"
                else
                    printf '%s' ". Jobs: only the prefixes in ZOS_READ_JES_JOBNAME_PREFIXES and ZOS_READ_JES_OWNER_PREFIXES"
                fi ;;
        esac
        case "${ZOS_READ_SPOOL_DDS:+,$(printf '%s' "${ZOS_READ_ENABLED_TOOLS:-}" | tr '\n' ',' | tr -d ' \t\r'),}" in
            *,jes_spool_read,*)
                printf '%s' ". OUTPUT OF PROGRAMS, which can hold customer data: everybody in the groups ${ZOS_TOOL_GROUPS:-?} can read $ZOS_READ_SPOOL_DDS of these jobs" ;;
        esac
        # Tool research gives the two readers below only beside a listed tool.
        _zr_once=""
        [ "$(bool_flag TOOL_RESEARCH_ENABLED false)" = "true" ] && [ -n "$(printf '%s' "${TOOL_RESEARCH_TOOLS:-}" | tr -d ', \t\r\n')" ] ||
            _zr_once=", once tool research is on with at least one tool in TOOL_RESEARCH_TOOLS"
        [ "$(bool_flag ZOS_READ_PROGRAM_READER false)" != "true" ] ||
            printf '%s' ". PROGRAMS: everybody in the groups ${ZOS_TOOL_GROUPS:-?} can read as text, with the constants in them, the load modules that this connection may read$_zr_once"
        [ "$(bool_flag ZOS_READ_JAVA_READER false)" != "true" ] ||
            printf '%s' ". JAVA CLASSES: everybody in the groups ${ZOS_TOOL_GROUPS:-?} can read as text, with the constants in them, the Java classes and jars in z/OS UNIX that the z/OS user may read$_zr_once"
        describe_decompiler
        # While z/OS reads are on, the platform scrape of the agent is off (ADR-0012 D3(c)).
        [ "${METRICS_ENABLED:-false}" != "true" ] ||
            printf '%s' ". Notice: the platform (UWM) scrape of the agent is disabled while z/OS reads are on: no ServiceMonitor rag-agent and no monitoring-namespace ingress to the agent port; /metrics stays on for in-namespace scrapes (the bundled collector)"
        unset _zr_dry _zr_once
    else
        printf '%s' "off (ZOS_READ_ENABLED=false)"
    fi
}

# Tool-directed research (ADR-0017 D10), default off. model_config.tool_research_config
# owns the refusals (validate.sh preflight, map_values.py before any mutation). The
# selection is described only while on, so an unset key changes no script output.
resolve_tool_research() {
    TOOL_RESEARCH_ENABLED=$(bool_flag TOOL_RESEARCH_ENABLED false)
    SITE_TOOLS_ENABLED=$(bool_flag SITE_TOOLS_ENABLED false)
    export TOOL_RESEARCH_ENABLED SITE_TOOLS_ENABLED
    [ "$TOOL_RESEARCH_ENABLED" = "true" ] || return 0
    check_secret_name "${TOOL_RESEARCH_PIPE_SECRET:-}" TOOL_RESEARCH_PIPE_SECRET
    check_secret_name "${TOOL_RESEARCH_AUDIT_SECRET:-}" TOOL_RESEARCH_AUDIT_SECRET
    check_secret_name "${TOOL_RESEARCH_SPLUNK_SECRET:-}" TOOL_RESEARCH_SPLUNK_SECRET
}

# The tools of tool research; operator_keys.py --write writes them from src/rosetta/tool_names.py.
TOOL_NAMES="dataset_read, manuals_search, splunk_search, read_file, read_job_log, member_list, job_status, jes_spool_read, splunk_explore, dataset_list, dataset_lines, search_code, list_repository_tree, list_pipelines, list_pipeline_jobs, list_issues, get_issue, list_issue_notes, list_commits, list_merge_requests, get_merge_request, get_merge_request_diffs, list_projects, uss_read, uss_list"

describe_tool_research() {
    printf '%s' "on (TOOL_RESEARCH_ENABLED=true), tools ${TOOL_RESEARCH_TOOLS:-none}; every answer level may use a listed tool that its source registers, for the users its source permits"
    [ "$SITE_TOOLS_ENABLED" != "true" ] ||
        printf '%s' ". TOOLS OF THE SITE: Deployment rag-site-tools (1 replica, agent image) runs their code; reached only from the agent, reaches nothing; site_tools.py status says what is offered"
}

# The Secret of department model keys (docs/agent.md#caller-model-keys), before mutation: every
# entry DEPARTMENT_KEY_GROUPS names is present and not empty. The agent pod cannot start without
# the Secret. No group name or value is printed.
require_department_keys() {
    [ -n "${DEPARTMENT_KEY_GROUPS:-}" ] || return 0
    _entries=$(printf '%s' "$DEPARTMENT_KEY_GROUPS" | tr ',' '\n' | sed 's/.*=//') || die "DEPARTMENT_KEY_GROUPS cannot be read"
    for _entry in $_entries; do
        require_secret_keys rag-department-keys "$_entry"
    done
    unset _entries _entry
}

# Whether Secret $1 key $2 is >=32 of A-Z a-z 0-9 _ - (no newline); its bytes
# go to the check on a pipe, never argv, a file or output.
zos_secret_shape_ok() {
    $KC -n "$NAMESPACE" get secret "$1" -o "jsonpath={.data['$2']}" 2>/dev/null |
        base64 -d 2>/dev/null |
        python3 -I -c 'import re, sys; sys.exit(re.fullmatch(rb"[A-Za-z0-9_-]{32,}", sys.stdin.buffer.read()) is None)'
}

# No line end in the user or the password of Secret $1. The values go to the check on a pipe only.
require_zos_user_form() {
    [ -n "$1" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _zf_key=$($KC -n "$NAMESPACE" get secret "$1" -o "jsonpath={.data['ftp-user']} {.data['ftp-password']}" 2>/dev/null | python3 -I -c '
import base64, sys
for key, value in zip(("ftp-user", "ftp-password"), sys.stdin.read().split()):
    if set(base64.b64decode(value)) & set(b"\r\n"):
        sys.exit(print(key))
' 2>/dev/null) || _zf_key=""
    [ -z "$_zf_key" ] ||
        die "E_ZOS_LINE_END: Secret $1 key $_zf_key holds a line end, CR or LF, and the bridge does not start with it: write it again without one (docs/deploy.md#zos-logon-stop); the value is not shown"
}

# "WORKLOAD USER_SECRET TOKEN_SECRET" for each connector of the systems file; nothing without one.
zos_connectors() {
    [ -z "${AIRGAP_SYSTEMS:-}" ] || python3 -I -B scripts/airgap/systems_file.py --connectors
}

# The Secret of the worker that reaches goals (the systems file's goals block), nothing where none runs, which
# keys of the operator file decide too.
goals_secret() {
    [ -z "${AIRGAP_SYSTEMS:-}" ] || (export_operator_env; python3 -I -B scripts/airgap/systems_file.py --goals-secret)
}

# The Secrets of the systems file's connectors: each key present, each bearer long enough, and no z/OS user
# with its password, and no bearer, in two of them. Values go to the comparison on a pipe only.
require_zos_connector_secrets() {
    _zc_all=$(zos_connectors) || exit 1
    while read -r _zc_name _zc_user _zc_token; do
        require_secret_keys "$_zc_user" ftp-user ftp-password
        require_zos_user_form "$_zc_user"
        require_secret_keys "$_zc_token" bridge-token
        [ "${AIRGAP_DRYRUN:-0}" = "1" ] || zos_secret_shape_ok "$_zc_token" bridge-token ||
            die "E_ZOS_BRIDGE_TOKEN: Secret $_zc_token key bridge-token must be at least 32 characters, each A-Z, a-z, 0-9, '_' or '-' (no newline); the value is not shown"
    done <<EOF
$_zc_all
EOF
    _zc_keys=$(python3 -I -B scripts/airgap/systems_file.py --program-keys) || exit 1
    for _zc_key in $_zc_keys; do
        require_secret_keys "$_zc_key" llm-api-key
    done
    _zc_key=$(goals_secret) || exit 1
    if [ -n "$_zc_key" ]; then
        require_secret_keys "$_zc_key" goals-token llm-api-key
        [ "${AIRGAP_DRYRUN:-0}" = "1" ] || zos_secret_shape_ok "$_zc_key" goals-token ||
            die "E_GOALS_TOKEN: Secret $_zc_key key goals-token must be at least 32 characters, each A-Z, a-z, 0-9, '_' or '-' (no newline); the value is not shown"
    fi
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _zc_same=$(printf '%s\n' "$_zc_all" | while read -r _zc_name _zc_user _zc_token; do
        printf '%s ' "$_zc_name"
        $KC -n "$NAMESPACE" get secret "$_zc_user" -o "jsonpath={.data['ftp-user']} {.data['ftp-password']} " 2>/dev/null
        $KC -n "$NAMESPACE" get secret "$_zc_token" -o "jsonpath={.data['bridge-token']}" 2>/dev/null
        echo
    done | python3 -I -c '
import sys
seen = {}
for line in sys.stdin:
    fields = line.split()
    if len(fields) != 4:
        sys.exit(1)
    name, user, password, token = fields
    for what, value in (("z/OS user with the same password", (user, password)), ("bridge-token", token)):
        first = seen.setdefault((what, value), name)
        if first != name:
            sys.exit(print(f"{first} and {name} hold the same {what}"))
') || die "the Secrets of the z/OS connectors could not be compared"
    [ -z "$_zc_same" ] ||
        die "E_ZOS_SHARED_SECRET: $_zc_same: no two connectors may hold one password or one token, or a refused logon would be repeated and one leaked token would open two systems; the values are not shown"
    unset _zc_all _zc_same _zc_name _zc_user _zc_token _zc_keys _zc_key
}

# Bridge, agent and Open WebUI Secrets, before mutation: key presence plus the
# bridge token and Pipe secret shapes (>=32 of A-Z a-z 0-9 _ -), so a short or
# multi-line value never becomes the only caller check.
require_zos_read_secrets() {
    [ "${ZOS_READ_ENABLED:-false}" = "true" ] || return 0
    if [ "${DECOMPILER_ENABLED:-false}" = "true" ] && [ -n "${DECOMPILER_SECRET:-}" ]; then
        require_secret_keys "$DECOMPILER_SECRET" decompiler-token
        [ "${AIRGAP_DRYRUN:-0}" = "1" ] || zos_secret_shape_ok "$DECOMPILER_SECRET" decompiler-token ||
            die "E_DECOMPILER_TOKEN: Secret $DECOMPILER_SECRET key decompiler-token must be at least 32 characters, each A-Z, a-z, 0-9, '_' or '-' (no newline); the value is not shown"
    fi
    [ -z "${AIRGAP_SYSTEMS:-}" ] || require_zos_connector_secrets
    require_secret_keys "${ZOS_READ_SECRET:-}" ftp-user ftp-password
    require_zos_user_form "${ZOS_READ_SECRET:-}"
    require_secret_keys "${ZOS_BRIDGE_TOKEN_SECRET:-}" bridge-token
    # The docs Pipe's secret, whenever reads are on: the agent plans a read
    # only for a request that carries it.
    require_secret_keys "${ZOS_READ_PIPE_SECRET:-}" pipe-secret
    # The docs Pipe's audit-tag key (ADR-0012 D3(d)), in its own Secret, while
    # Open WebUI runs the Pipe: presence only (the Pipe enforces 32 bytes).
    [ "${OPENWEBUI_ENABLED:-true}" != "true" ] ||
        require_secret_keys "${ZOS_READ_AUDIT_SECRET:-}" "${ZOS_READ_AUDIT_SECRET_KEY:-audit-key}"
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    if [ -n "${ZOS_BRIDGE_TOKEN_SECRET:-}" ] && ! zos_secret_shape_ok "$ZOS_BRIDGE_TOKEN_SECRET" bridge-token; then
        die "E_ZOS_BRIDGE_TOKEN: Secret $ZOS_BRIDGE_TOKEN_SECRET key bridge-token must be at least 32 characters, each A-Z, a-z, 0-9, '_' or '-' (no newline); the value is not shown"
    fi
    if [ -n "${ZOS_READ_PIPE_SECRET:-}" ] && ! zos_secret_shape_ok "$ZOS_READ_PIPE_SECRET" pipe-secret; then
        die "E_ZOS_PIPE_SECRET: Secret $ZOS_READ_PIPE_SECRET key pipe-secret must be at least 32 characters, each A-Z, a-z, 0-9, '_' or '-' (no newline); the value is not shown"
    fi
}

# Whether Secret $1 key $2 and Secret $3 key $4 hold the same nonempty value; the
# values go to the comparison on a pipe, never argv, a file or output.
secret_values_equal() {
    {
        $KC -n "$NAMESPACE" get secret "$1" -o "jsonpath={.data['$2']}" 2>/dev/null; echo
        $KC -n "$NAMESPACE" get secret "$3" -o "jsonpath={.data['$4']}" 2>/dev/null; echo
    } | python3 -I -c 'import hmac, sys; a, b = (sys.stdin.buffer.read().split(b"\n") + [b"", b""])[:2]; sys.exit(not (a and hmac.compare_digest(a, b)))'
}

# What decides by the user's groups: a key here that is neither empty nor false needs the signed
# statement. model_config.py GROUP_STATEMENT_USERS is the same list (a test compares them).
GROUP_STATEMENT_USERS="ZOS_READ_ENABLED SPLUNK_GATEWAY_ENABLED GITLAB_GATEWAY_ENABLED DEPARTMENT_KEY_GROUPS SITE_TOOL_AUTHOR_GROUPS MANUAL_ACCESS_FILE"
group_statement_user() {
    for _gs_user in $GROUP_STATEMENT_USERS; do
        eval "case \"\${$_gs_user:-false}\" in false) ;; *) echo $_gs_user; return 0 ;; esac"
    done
}

# The Secret of the signed group statement (docs/agent.md#user-groups), while something needs it:
# present, well formed, and the value of no other Secret an operator key names, a rotation's
# previous key included. Digests are compared in one process; nothing is printed or stored.
GROUP_STATEMENT_SECRET=rag-group-statement
require_group_statement_secret() {
    _gs_for=$(group_statement_user)
    [ -n "$_gs_for" ] || return 0
    [ "${OPENWEBUI_ENABLED:-true}" = "true" ] && [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _gs_present=$($KC -n "$NAMESPACE" get secret "$GROUP_STATEMENT_SECRET" \
        -o 'go-template={{if index .data "statement-key"}}present{{end}}' 2>/dev/null) || _gs_present=""
    [ "$_gs_present" = present ] || die "E_GROUP_STATEMENT_SECRET: $_gs_for is set and Secret $GROUP_STATEMENT_SECRET (key statement-key) cannot be read in namespace '$NAMESPACE': without it the agent knows no user's groups and permits nobody. Create it first (docs/deploy.md#tool-groups)"
    zos_secret_shape_ok "$GROUP_STATEMENT_SECRET" statement-key ||
        die "E_GROUP_STATEMENT_SECRET: Secret $GROUP_STATEMENT_SECRET key statement-key must be at least 32 characters, each A-Z, a-z, 0-9, '_' or '-' (no newline); the value is not shown"
    {
        $KC -n "$NAMESPACE" get secret "$GROUP_STATEMENT_SECRET" -o 'go-template={{range .data}}{{.}}{{"\n"}}{{end}}'
        echo --
        for _gs_key in $_OPERATOR_ENV_KEYS; do
            case "$_gs_key" in *_SECRET) eval "_gs_name=\${$_gs_key:-}" ;; *) continue ;; esac
            [ -z "$_gs_name" ] || $KC -n "$NAMESPACE" get secret "$_gs_name" -o 'go-template={{range .data}}{{.}}{{"\n"}}{{end}}' 2>/dev/null || true
        done
    } | python3 -I -c '
import base64, binascii, hashlib, hmac, sys
def digest(line):
    try:
        return hashlib.sha256(base64.b64decode(line).strip()).digest()
    except binascii.Error:
        return b""
own, _, others = sys.stdin.buffer.read().partition(b"--\n")
own, others = ([digest(line) for line in part.split()] for part in (own, others))
sys.exit(not own or any(hmac.compare_digest(a, b) for a in own for b in others))' ||
        die "E_GROUP_STATEMENT_SECRET_REUSED: Secret $GROUP_STATEMENT_SECRET holds a value that another Secret of this deployment holds: whoever can read that one could state any group. Give statement-key a value of its own (docs/deploy.md#tool-groups); no value is shown"
    unset _gs_present _gs_key _gs_name _gs_for
}

# The tool-research mode's own Secret (ADR-0017 D4), before mutation: key presence,
# the shape the agent and the docs Pipe accept (>=32 of A-Z a-z 0-9 _ -), and a value
# that is not the z/OS read's Pipe secret. Both travel in one header, so one value in
# both would let each request pass as the other; the two are compared whenever both
# Secrets are named, with z/OS reads on or off, so two named Secrets holding one value
# are refused with reads off too. A z/OS Secret that is not named, or is named and does
# not exist yet (reads off), has no value to equal: the first run with both values is
# the one that can refuse.
# No Secret named: nothing to read here (the mapper refuses a listed tool without one).
# With splunk_search listed, the agent's own bearer at the Splunk gateway too (ADR-0017 D4):
# key presence and the same shape. The agent's own bearer at the GitLab gateway the same
# way, and a value that is not the gateway's GitLab token: only the gateway holds that
# token (ADR-0014 D3).
require_tool_research_secrets() {
    [ "${TOOL_RESEARCH_ENABLED:-false}" = "true" ] || return 0
    [ -n "${TOOL_RESEARCH_PIPE_SECRET:-}" ] || return 0
    require_secret_keys "$TOOL_RESEARCH_PIPE_SECRET" pipe-secret
    # The entry's own audit-tag key, while z/OS reads are off and Open WebUI runs the
    # Pipe (with reads on the tag key is the read's, checked with the read's Secrets):
    # presence only (the Pipe enforces 32 bytes).
    if [ "${ZOS_READ_ENABLED:-false}" != "true" ] && [ "${OPENWEBUI_ENABLED:-true}" = "true" ]; then
        require_secret_keys "${TOOL_RESEARCH_AUDIT_SECRET:-}" "${TOOL_RESEARCH_AUDIT_SECRET_KEY:-audit-key}"
    fi
    # The agent's gateway Secret is checked whenever it is named: a site prepares it before it
    # lists splunk_search (the mapper refuses the listing until ADR-0017 D6's precondition holds).
    _tr_splunk=false
    [ -z "${TOOL_RESEARCH_SPLUNK_SECRET:-}" ] || _tr_splunk=true
    [ "$_tr_splunk" != true ] || require_secret_keys "${TOOL_RESEARCH_SPLUNK_SECRET:-}" agent-secret
    [ -z "${TOOL_RESEARCH_GITLAB_SECRET:-}" ] || require_secret_keys "$TOOL_RESEARCH_GITLAB_SECRET" agent-secret
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    zos_secret_shape_ok "$TOOL_RESEARCH_PIPE_SECRET" pipe-secret ||
        die "E_TOOL_RESEARCH_PIPE_SECRET: Secret $TOOL_RESEARCH_PIPE_SECRET key pipe-secret must be at least 32 characters, each A-Z, a-z, 0-9, '_' or '-' (no newline); the value is not shown"
    # One Secret named for both is the mapper's refusal, by name; here, two Secrets, one value.
    if [ -n "${ZOS_READ_PIPE_SECRET:-}" ] &&
        [ "$TOOL_RESEARCH_PIPE_SECRET" != "$ZOS_READ_PIPE_SECRET" ] &&
        secret_values_equal "$TOOL_RESEARCH_PIPE_SECRET" pipe-secret "$ZOS_READ_PIPE_SECRET" pipe-secret; then
        die "E_TOOL_RESEARCH_PIPE_SECRET_REUSED: Secret $TOOL_RESEARCH_PIPE_SECRET key pipe-secret holds the value of Secret $ZOS_READ_PIPE_SECRET key pipe-secret: the tool-research entry has a secret of its own, rotated apart from the z/OS read's (ADR-0017 D4); neither value is shown"
    fi
    if [ "$_tr_splunk" = true ] && [ -n "${TOOL_RESEARCH_SPLUNK_SECRET:-}" ]; then
        zos_secret_shape_ok "$TOOL_RESEARCH_SPLUNK_SECRET" agent-secret ||
            die "E_TOOL_RESEARCH_SPLUNK_SECRET: Secret $TOOL_RESEARCH_SPLUNK_SECRET key agent-secret must be at least 32 characters, each A-Z, a-z, 0-9, '_' or '-' (no newline); the value is not shown"
    fi
    if [ -n "${TOOL_RESEARCH_GITLAB_SECRET:-}" ]; then
        zos_secret_shape_ok "$TOOL_RESEARCH_GITLAB_SECRET" agent-secret ||
            die "E_TOOL_RESEARCH_GITLAB_SECRET: Secret $TOOL_RESEARCH_GITLAB_SECRET key agent-secret must be at least 32 characters, each A-Z, a-z, 0-9, '_' or '-' (no newline); the value is not shown"
        if [ -n "${GITLAB_GATEWAY_SECRET:-}" ] &&
            secret_values_equal "$TOOL_RESEARCH_GITLAB_SECRET" agent-secret "$GITLAB_GATEWAY_SECRET" gitlab-token; then
            die "E_TOOL_RESEARCH_GITLAB_SECRET_REUSED: Secret $TOOL_RESEARCH_GITLAB_SECRET key agent-secret holds the value of Secret $GITLAB_GATEWAY_SECRET key gitlab-token: the agent's bearer at the GitLab gateway is never the gateway's GitLab token (ADR-0017 D4; ADR-0014 D3); neither value is shown"
        fi
    fi
}

# The decompiler's image (docs/deploy.md#decompiler) has the tag of its sources. With a packed MANIFEST the release must
# name that very image, or nothing signed says what the registry has to hold; its file may have stayed behind.
require_decompiler_image() {
    _dc_tag=$(python3 -I scripts/airgap/decompiler_image.py) || die "the tag of the decompiler's image cannot be read from its sources"
    [ -n "${MANIFEST:-}" ] || return 0
    _packed_ref=$(release_fact fact "$MANIFEST" decompiler) || _packed_ref=""
    [ -n "$_packed_ref" ] || die "DECOMPILER_ENABLED=true needs the decompiler's image, and this release was packed without it (MANIFEST.txt has no line decompiler:): set DECOMPILER_ENABLED=false, or install a release that has it"
    [ "${_packed_ref##*:}" = "$_dc_tag" ] || die "the decompiler's image of this checkout's sources is rosetta-decompiler:$_dc_tag, but MANIFEST.txt names ${_packed_ref##*/}: wrong bundle for this checkout, or a file was added to images/decompiler or src/rosetta/decompiler"
}

# Open WebUI pin (ADR-0007): recorded (not sha256:PENDING), equal to the chart's
# images.openwebui repository/tag and, with a packed MANIFEST, to the bundle's.
require_openwebui_pin() {
    pin_recorded rosetta-openwebui || die "OPENWEBUI_ENABLED=true needs the Open WebUI digest recorded in images.txt (currently sha256:PENDING, pending #1073 qualification); record it on the connected host and repack, or opt out with OPENWEBUI_ENABLED=false"
    _owui_src=$(awk '$1 !~ /^#/ && $1 ~ /rosetta-openwebui/ {print $1; exit}' images.txt)
    _chart_values=charts/rosetta/values.yaml
    # images.openwebui (indented), not the top-level openwebui settings block.
    _chart_repo=$(awk '/^[[:space:]]+openwebui:/{f=1;next} f&&/^[[:space:]]*repository:/{print $2;exit} f&&/^[^[:space:]]/{exit}' "$_chart_values" | tr -d "\"'")
    _chart_tag=$(awk '/^[[:space:]]+openwebui:/{f=1;next} f&&/^[[:space:]]*tag:/{print $2;exit} f&&/^[^[:space:]]/{exit}' "$_chart_values" | tr -d "\"'")
    case "$_owui_src" in
        *"/$_chart_repo:$_chart_tag") ;;
        *) die "OPENWEBUI_ENABLED=true needs the images.txt Open WebUI pin ($_owui_src) to match the chart's images.openwebui repository/tag ($_chart_repo:$_chart_tag); change both together" ;;
    esac
    if [ -n "${MANIFEST:-}" ]; then
        _packed_ref=$(release_fact fact "$MANIFEST" openwebui) || _packed_ref=""
        [ -n "$_packed_ref" ] || die "OPENWEBUI_ENABLED=true needs an openwebui entry in the packed MANIFEST: the bundle was packed without the Open WebUI image; record the pin and repack"
        [ "$_packed_ref" = "$(pin_from_images_txt rosetta-openwebui)" ] || die "OPENWEBUI_ENABLED=true needs the packed MANIFEST openwebui pin to equal images.txt: wrong bundle for this checkout"
    fi
    # The pod's allow-list proxy (ADR-0007 E1) is a second image of the same
    # front end: the same three checks.
    pin_recorded nginx-unprivileged || die "OPENWEBUI_ENABLED=true needs the allow-list proxy digest (nginx-unprivileged) recorded in images.txt (ADR-0007 E1); record it on the connected host and repack"
    _proxy_src=$(awk '$1 !~ /^#/ && $1 ~ /nginx-unprivileged/ {print $1; exit}' images.txt)
    _proxy_repo=$(awk '/^[[:space:]]+openwebuiProxy:/{f=1;next} f&&/^[[:space:]]*repository:/{print $2;exit} f&&/^[^[:space:]]/{exit}' "$_chart_values" | tr -d "\"'")
    _proxy_tag=$(awk '/^[[:space:]]+openwebuiProxy:/{f=1;next} f&&/^[[:space:]]*tag:/{print $2;exit} f&&/^[^[:space:]]/{exit}' "$_chart_values" | tr -d "\"'")
    case "$_proxy_src" in
        *"/$_proxy_repo:$_proxy_tag") ;;
        *) die "OPENWEBUI_ENABLED=true needs the images.txt allow-list proxy pin ($_proxy_src) to match the chart's images.openwebuiProxy repository/tag ($_proxy_repo:$_proxy_tag); change both together" ;;
    esac
    if [ -n "${MANIFEST:-}" ]; then
        _packed_proxy=$(release_fact fact "$MANIFEST" openwebui_proxy) || _packed_proxy=""
        [ -n "$_packed_proxy" ] || die "OPENWEBUI_ENABLED=true needs an openwebui_proxy entry in the packed MANIFEST: the bundle was packed without the allow-list proxy image; repack"
        [ "$_packed_proxy" = "$(pin_from_images_txt nginx-unprivileged)" ] || die "OPENWEBUI_ENABLED=true needs the packed MANIFEST openwebui_proxy pin to equal images.txt: wrong bundle for this checkout"
    fi
    unset _owui_src _chart_values _chart_repo _chart_tag _packed_ref _proxy_src _proxy_repo _proxy_tag _packed_proxy
}

# Namespace service CA (public) as the Route destinationCACertificate.
# $1 = output file. Empty or non-PEM content fails closed.
fetch_route_destination_ca() {
    $KC -n "$NAMESPACE" get configmap openshift-service-ca.crt \
        -o 'jsonpath={.data.service-ca\.crt}' > "$1" || die "cannot read namespace service CA (ConfigMap openshift-service-ca.crt)"
    grep -q -- '-----BEGIN CERTIFICATE-----' "$1" || die "namespace service CA (ConfigMap openshift-service-ca.crt key service-ca.crt) is empty or not a PEM certificate bundle"
}

# Pre-mutation Route inventory: refuse any Route that reaches the agent, Qdrant, the
# feedback store or Open WebUI other than the chart-owned rag-openwebui Route. A
# chart-owned rag-agent Route is the retired console Route (ADR-0018): it sets
# OWNED_ROUTE_PRESENT and deploy deletes it before the release; a foreign one refuses.
# Given the service CA in $1, sets OPENWEBUI_ROUTE_INCOMPATIBLE. Routes that cannot
# be listed cannot prove no public path: fail closed.
check_route_exposure() {
    OWNED_ROUTE_PRESENT=0
    OPENWEBUI_ROUTE_INCOMPATIBLE=0
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _route_apis=$($KC api-resources -o name) || die "cannot discover the Route API"
    if ! printf '%s\n' "$_route_apis" | grep -qx 'routes.route.openshift.io'; then
        [ "${OPENWEBUI_ENABLED:-false}" != "true" ] || die "OPENWEBUI_ENABLED=true but this cluster does not serve routes.route.openshift.io (OpenShift required)"
        return 0
    fi
    _route_json=$($KC -n "$NAMESPACE" get routes.route.openshift.io -o json) || die "cannot list Routes in namespace '$NAMESPACE'; without it the absence of an unauthenticated public path cannot be proven (grant namespace-scoped list on routes, not cluster-admin)"
    if [ "${OPENWEBUI_ENABLED:-false}" = "true" ] && [ -n "${1:-}" ]; then
        _route_owui="--openwebui=enabled:$1:${OPENWEBUI_HOST:-}"
    elif [ "${OPENWEBUI_ENABLED:-false}" = "true" ]; then
        _route_owui="--openwebui=enabled"
    else
        _route_owui="--openwebui=disabled"
    fi
    _route_out=$(printf '%s' "$_route_json" | python3 -I scripts/airgap/check_route_exposure.py "$_route_owui" inventory "$NAMESPACE" "$QDRANT_RELEASE" "${QDRANT_RELEASE}-headless" rag-feedback rag-agent-pods rag-goals rag-decompiler rag-site-tools) || exit 1
    case "$_route_out" in
        *owned-route-present*) OWNED_ROUTE_PRESENT=1 ;;
    esac
    case "$_route_out" in
        *openwebui-route-incompatible*) OPENWEBUI_ROUTE_INCOMPATIBLE=1 ;;
    esac
    unset _route_apis _route_json _route_out _route_owui
}

# ---- Leftovers of the retired console Route (ADR-0018) -----------------------
# Neither reads a Secret value: existence and metadata only.

# Before any change. The operator-created cookie Secret rag-agent-oauth-cookie is never
# deleted by deploy: the running release (and a rollback to it) may still mount it. While
# the live rag-agent Deployment or any pod in the namespace mounts it, sets
# RETIRED_COOKIE_IN_USE=1 (the first upgrade from a console-Route release, or a retry after
# it failed with the previous release's pods still running); once nothing mounts it, its
# presence refuses with the one delete command. An unreadable state refuses too.
check_retired_console_cookie() {
    RETIRED_COOKIE_IN_USE=0
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _cookie=$($KC -n "$NAMESPACE" get secret rag-agent-oauth-cookie --ignore-not-found -o name 2>/dev/null) ||
        die "cannot check for Secret rag-agent-oauth-cookie (the retired console Route's cookie Secret) in namespace '$NAMESPACE'; grant namespace-scoped get on secrets, not cluster-admin"
    if [ -n "$_cookie" ]; then
        _mounts=$($KC -n "$NAMESPACE" get deployment.apps/rag-agent --ignore-not-found \
            -o 'jsonpath={.spec.template.spec.volumes[*].secret.secretName}' 2>/dev/null) ||
            die "cannot read Deployment rag-agent to tell whether the running release still uses Secret rag-agent-oauth-cookie"
        _pod_mounts=$($KC -n "$NAMESPACE" get pods \
            -o 'jsonpath={.items[*].spec.volumes[*].secret.secretName}' 2>/dev/null) ||
            die "cannot list pods to tell whether a running release still uses Secret rag-agent-oauth-cookie"
        case " $_mounts $_pod_mounts " in
            *" rag-agent-oauth-cookie "*) RETIRED_COOKIE_IN_USE=1 ;;
            *) die "Secret rag-agent-oauth-cookie belongs to the retired console Route and no running release uses it; once this release is accepted, delete it and re-run: $KC -n $NAMESPACE delete secret rag-agent-oauth-cookie" ;;
        esac
    fi
    unset _cookie _mounts _pod_mounts
}

# After a successful rollout. The service CA issued rag-agent-tls for the console Route's
# Service annotation, which the release no longer renders; the Secret outlives it. Delete it
# only when the live Service no longer requests it and the service CA issued it for
# rag-agent; a Secret of that name from anything else stays. A failed delete fails.
retire_console_serving_secret() {
    _requested=$($KC -n "$NAMESPACE" get service/rag-agent \
        -o 'jsonpath={.metadata.annotations.service\.beta\.openshift\.io/serving-cert-secret-name}' 2>/dev/null) ||
        die "cannot read Service rag-agent after the release; the retired serving certificate Secret rag-agent-tls was not checked"
    [ "$_requested" != "rag-agent-tls" ] ||
        die "Service rag-agent still requests serving certificate Secret rag-agent-tls after the release; it was not deleted. Find what re-added the annotation, then re-run airgap:deploy"
    _tls=$($KC -n "$NAMESPACE" get secret rag-agent-tls --ignore-not-found \
        -o 'jsonpath={.metadata.name}/{.metadata.annotations.service\.beta\.openshift\.io/originating-service-name}' 2>/dev/null) ||
        die "cannot read Secret rag-agent-tls metadata after the release; delete it if the service CA issued it for rag-agent: $KC -n $NAMESPACE delete secret rag-agent-tls"
    case "$_tls" in
        "") ;;
        rag-agent-tls/rag-agent)
            $KC -n "$NAMESPACE" delete secret rag-agent-tls --ignore-not-found >/dev/null 2>&1 ||
                die "cannot delete the retired console serving certificate Secret rag-agent-tls; run: $KC -n $NAMESPACE delete secret rag-agent-tls"
            echo "==> Removed Secret rag-agent-tls (the retired console Route's serving certificate)" ;;
        *) echo "==> Notice: Secret rag-agent-tls was not issued by the service CA for Service rag-agent; left in place" ;;
    esac
    unset _requested _tls
}

# After release, rag-openwebui's Route must be its reencrypt contract on
# OPENWEBUI_HOST: a readable mismatch is deleted and fails; unknown state fails.
verify_openwebui_route() {
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || return 0
    _route_json=$($KC -n "$NAMESPACE" get route.route.openshift.io/rag-openwebui -o json) || die "Route rag-openwebui cannot be read after the release; front-end exposure is NOT verified"
    printf '%s' "$_route_json" | python3 -I scripts/airgap/check_app_ownership.py "$NAMESPACE" ||
        die "Route rag-openwebui ownership is not established; cannot safely remove it and front-end exposure is NOT verified"
    if ! printf '%s' "$_route_json" | python3 -I scripts/airgap/check_route_exposure.py verify-openwebui "$NAMESPACE" "$1" "${OPENWEBUI_HOST:-}"; then
        $KC -n "$NAMESPACE" delete route.route.openshift.io/rag-openwebui --ignore-not-found >/dev/null 2>&1 ||
            die "Route rag-openwebui is not its contract AND could not be deleted: run '$KC -n $NAMESPACE delete route rag-openwebui' now"
        die "Route rag-openwebui did not converge to its reencrypt contract; it was deleted. Fix the cause and re-run airgap:deploy"
    fi
    unset _route_json
    echo "==> Route rag-openwebui verified: Service rag-openwebui port https, reencrypt, HTTP redirected, host and destination CA match"
}

# The Pipe ConfigMap mount does not roll the pod: the kubelet serves the old
# projection until its next sync (~1 min), then swaps it whole. So wait until
# every mounted file the deploy installs from hashes to this release's before
# any installer runs. $1 = repository docs Pipe sha256.
wait_openwebui_pipe_mount() {
    _want=$1
    _names=""
    _goals=$(goals_secret)  # the chart mounts the commands for tasks only with goals on
    for _f in charts/rosetta/files/openwebui/provision_pipe.py \
              charts/rosetta/files/openwebui/prompts.json \
              charts/rosetta/files/openwebui/provision_prompts.py \
              ${_goals:+charts/rosetta/files/openwebui/goal_prompts.json}; do
        _h=$(sha256sum "$_f" | awk '{print $1}')
        [ "${#_h}" -eq 64 ] || die "cannot hash the repository file $_f"
        _names="$_names ${_f##*/}"
        _want="$_want
$_h"
    done
    _wait=${AIRGAP_TEST_PIPE_MOUNT_WAIT_S:-180}  # test-only overrides
    _poll=${AIRGAP_TEST_PIPE_MOUNT_POLL_S:-3}
    case "$_wait$_poll" in *[!0-9]*|'') die "pipe mount wait overrides must be whole seconds" ;; esac
    [ "$_poll" -ge 1 ] || _poll=1
    _hash_py='import hashlib, sys
for name in ["docs_pipe.py", *sys.argv[2:]]:
    try:
        with open(sys.argv[1] + "/" + name, "rb") as f:
            print("rosetta-pipe-sha", hashlib.sha256(f.read()).hexdigest())
    except OSError:
        print("rosetta-pipe-sha unreadable")'
    _start=$(date +%s)
    _said=""
    _read=""
    _err=""
    while :; do
        # One capture of both streams: hashes are tagged lines, so a stderr warning
        # cannot spoil a read; a failed exec keeps kubectl's error (no key on the line).
        # shellcheck disable=SC2086
        if _out=$($KC -n "$NAMESPACE" exec deploy/rag-openwebui -c openwebui -- \
            python3 -I -c "$_hash_py" /opt/rosetta/openwebui $_names 2>&1); then
            _read=1
            _seen=$(printf '%s\n' "$_out" | sed -n 's/^rosetta-pipe-sha //p')
        else
            _err=$(printf '%s\n' "$_out" | tail -n 3 | tr '\n' ' ')
            _seen=""
        fi
        [ "$_seen" != "$_want" ] || break
        _waited=$(( $(date +%s) - _start ))
        if [ "$_waited" -ge "$_wait" ]; then
            [ -n "$_read" ] ||
                die "the docs Pipe files could not be read in the Open WebUI pod within $_wait s; nothing was installed. Fix what kubectl reports, then re-run airgap:deploy. kubectl: ${_err:-no output}"
            die "the Open WebUI pod still mounts docs Pipe or shared-prompt files that differ from this release after $_wait s; nothing was installed. Wait a minute, then re-run airgap:deploy"
        fi
        [ -n "$_said" ] || { echo "==> waiting for the Open WebUI pod to see the new docs Pipe (ConfigMap mounts refresh about once a minute; up to $_wait s)"; _said=1; }
        sleep "$_poll"
    done
    unset _f _h _names _goals _want _wait _poll _hash_py _start _said _seen _waited _read _err _out
}

# Whether authors of site tools may send drafts: the chart renders the file and the proxy's rule for them then.
site_tool_authors() { [ "${SITE_TOOLS_ENABLED:-false}" = "true" ] && [ -n "${SITE_TOOL_AUTHOR_GROUPS:-}" ]; }

# Without authors the proxy has no rule for API keys, and Open WebUI keeps a permission that an admin gave a group. A key of such a group
# then reads its owner's settings with no end, so say it: from Open WebUI's own table, read only, without a name.
notice_openwebui_keys() {
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] && ! site_tool_authors || return 0
    _look='import json, sqlite3, sys
db = sqlite3.connect("file:" + sys.argv[1] + "?mode=ro", uri=True, timeout=10)
groups = [json.loads(one or "{}") or {} for (one,) in db.execute("SELECT permissions FROM \"group\"")]
print("rosetta-keys", any((one.get("features") or {}).get("api_keys") for one in groups))'
    case "$($KC -n "$NAMESPACE" exec deploy/rag-openwebui -c openwebui -- python3 -I -c "$_look" /app/backend/data/webui.db 2>/dev/null)" in
        *"rosetta-keys False"*) ;;
        *"rosetta-keys True"*) echo "==> Notice: a group in Open WebUI has the permission for API keys, and no authors of site tools are named. A key of its members opens their settings, a personal model key among them, for as long as it exists. An admin takes the permission from the group: Admin Panel, Users, Groups (docs/deploy.md#site-tool-drafts-off)" ;;
        *) echo "==> Notice: could not look whether a group in Open WebUI has the permission for API keys. Without authors of site tools none should have it (docs/deploy.md#site-tool-drafts-off)" ;;
    esac
    unset _look
}

# Install the docs Pipe via the hash-checked installer in the pod (ADR-0007 V2);
# the admin key (optional admin-api-key) goes on stdin only. Without it the
# first admin is not set up, or the key was removed after an install: say so and leave
# Open WebUI as it is.
provision_openwebui_pipe() {
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || { echo "[dryrun] docs Pipe would be installed into Open WebUI"; return 0; }
    # As the chart mounts it: with authors of site tools the file for their drafts follows it (rosetta.docsPipe).
    _pipe_drafts=""
    ! site_tool_authors || _pipe_drafts=charts/rosetta/files/openwebui/docs_pipe_drafts.py
    # shellcheck disable=SC2086
    _pipe_sha=$(cat charts/rosetta/files/openwebui/docs_pipe.py $_pipe_drafts |
        sha256sum | awk '{print $1}') ||
        die "cannot hash the repository docs Pipe"
    _key_b64=$($KC -n "$NAMESPACE" get secret "$OPENWEBUI_SECRET" -o "jsonpath={.data['admin-api-key']}" 2>/dev/null) || _key_b64=""
    if [ -z "$_key_b64" ]; then
        _unsaved=""
        [ "${FEEDBACK_ENABLED:-false}" != "true" ] ||
            _unsaved=" If that Pipe is from an earlier release, chats may not be saved in the feedback store until this release's Pipe is installed, and cannot be added later: the agent log then warns 'chat turns are answered but not saved in the feedback store'."
        # A menu hides the three old entries, and its own have no row yet.
        case "${AIRGAP_MODELS:-}" in
            *'"menu":{"'*) echo "==> Notice: the models file has a menu, so users see no model in the list until this step has run with an admin-api-key" ;;
        esac
        echo "==> Notice: docs Pipe NOT installed: Secret $OPENWEBUI_SECRET has no admin-api-key yet. Sign in once as an IdP admin (OPENWEBUI_OIDC_ADMIN_ROLES), create an API key, add it to the Secret as admin-api-key and re-run airgap:deploy (docs/deploy.md). Until then a first install offers no model, and an Open WebUI that already has a docs Pipe goes on answering with it.$_unsaved"
        unset _pipe_sha _pipe_drafts _key_b64 _unsaved
        return 0
    fi
    wait_openwebui_pipe_mount "$_pipe_sha"
    printf '%s' "$_key_b64" | base64 -d 2>/dev/null |
        $KC -n "$NAMESPACE" exec -i deploy/rag-openwebui -c openwebui -- \
            python3 /opt/rosetta/openwebui/provision_pipe.py "$_pipe_sha" ||
        die "docs Pipe was not installed into Open WebUI (see the installer refusal above); the front end has no verified model"
    unset _pipe_sha _pipe_drafts _key_b64
}

# Converge shared prompt templates (chat `/` commands, with goals on also those for tasks) via the
# hash-checked installer after the Pipe (whose mount wait covers the prompt files and this installer),
# same admin key on stdin. A stale mount is refused and
# an absent one fails the exec; nothing changes and a re-run converges.
provision_openwebui_prompts() {
    [ "${AIRGAP_DRYRUN:-0}" != "1" ] || { echo "[dryrun] shared prompts would be converged in Open WebUI"; return 0; }
    _prompts_sha=$(sha256sum charts/rosetta/files/openwebui/prompts.json | awk '{print $1}') ||
        die "cannot hash the repository shared prompts"
    _prompts_inst_sha=$(sha256sum charts/rosetta/files/openwebui/provision_prompts.py | awk '{print $1}') ||
        die "cannot hash the repository shared-prompt installer"
    _goal_prompts_sha=""
    [ -z "$(goals_secret)" ] || _goal_prompts_sha=$(sha256sum charts/rosetta/files/openwebui/goal_prompts.json | awk '{print $1}') ||
        die "cannot hash the repository commands for tasks"
    _key_b64=$($KC -n "$NAMESPACE" get secret "$OPENWEBUI_SECRET" -o "jsonpath={.data['admin-api-key']}" 2>/dev/null) || _key_b64=""
    if [ -z "$_key_b64" ]; then
        echo "==> Notice: shared prompts NOT provisioned: Secret $OPENWEBUI_SECRET has no admin-api-key yet (see the docs Pipe notice above)."
        unset _prompts_sha _prompts_inst_sha _goal_prompts_sha _key_b64
        return 0
    fi
    printf '%s' "$_key_b64" | base64 -d 2>/dev/null |
        $KC -n "$NAMESPACE" exec -i deploy/rag-openwebui -c openwebui -- \
            python3 /opt/rosetta/openwebui/provision_prompts.py "$_prompts_sha" "$_prompts_inst_sha" ${_goal_prompts_sha:+"$_goal_prompts_sha"} ||
        die "shared prompts were not provisioned in Open WebUI (see the installer refusal above; a mounted file that trails the release clears within a minute): re-run airgap:deploy"
    unset _prompts_sha _prompts_inst_sha _goal_prompts_sha _key_b64
}
