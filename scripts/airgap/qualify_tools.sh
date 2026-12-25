#!/bin/sh
# Tool-research qualification (ADR-0017 D8): the one read-only command a person runs at the site
# before a tool of tool-directed research is switched on.
#
#   sh scripts/airgap/qualify_tools.sh [--tools TOOL[,TOOL...]] [--repeats N] [--model-id ID] [--calibration]
#   (TOOL: dataset_read, manuals_search, splunk_search, read_file, read_job_log, member_list, job_status,
#   jes_spool_read, splunk_explore, dataset_list, dataset_lines, search_code, list_repository_tree,
#   list_pipelines or list_pipeline_jobs, each once)
#
# It runs "python3 -m rosetta.eval.tool_qualification" in one agent pod
# (deploy/rag-agent, container agent) with the pod's own configuration, so the site's reasoning
# model answers. The rows' sources are fixtures that process starts: it contacts no z/OS,
# Splunk or GitLab, records no feedback and exports no span; the agent's start-up makes its
# usual read-only contacts (one Qdrant server-version read with the pod's read-only key, the
# model endpoints' start-up checks), and every turn calls the site's model. splunk_search needs the
# pod's own TOOL_RESEARCH_SPLUNK_PACED_CHECK and a deadline above 300 s; the module sets neither. It creates, changes and
# deletes no cluster object, and writes only a temporary fixture tree in the pod's /tmp, removed
# when it ends. The output is the text-free receipt (one JSON line per check, then the summary):
# counts, closed words and digests, never a question, answer, observation or model text.
# --model-id is one model of the models file (default: its first); a qualification holds for one model.
# --calibration labels the receipt as the calibration run (ADR-0017 D8 as amended).
# The exit code is the module's: 0 every row met its threshold, 1 a row failed or stayed
# inconclusive, 2 refused, 3 an unexpected error. The thresholds are proposed and pending
# the maintainer (docs/eval.md#tool-research-qualification).
#
# It needs exec on the agent pods of the namespace, and memory for one more agent process in
# the agent container while it runs (it loads the agent app once).

set -eu

. "$(dirname -- "$0")/common.sh"

# First, as in every stage: a retired key, or a tunable named on the Task command line.
refuse_retired_keys

usage="usage: $0 [--tools TOOL[,TOOL...]] [--repeats N] [--model-id ID] [--calibration] [--help|-h] (TOOL: dataset_read, manuals_search, splunk_search, read_file, read_job_log, member_list, job_status, jes_spool_read, splunk_explore, dataset_list, dataset_lines, search_code, list_repository_tree, list_pipelines or list_pipeline_jobs, each once)"
TOOLS=""
REPEATS=""
MODEL_ID=""
CALIBRATION=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --tools|--repeats|--model-id)
            [ "$#" -ge 2 ] || { echo "FAIL: $1 needs a value; $usage" >&2; exit 2; }
            case "$1" in --tools) TOOLS=$2 ;; --repeats) REPEATS=$2 ;; *) MODEL_ID=$2 ;; esac
            shift 2
            ;;
        --calibration)
            CALIBRATION=1
            shift
            ;;
        --help|-h)
            echo "$usage"
            exit 0
            ;;
        *)
            echo "FAIL: unknown argument (see --help); $usage" >&2
            exit 2
            ;;
    esac
done
tools_refused() {
    echo "FAIL: --tools lists dataset_read, manuals_search, splunk_search, read_file, read_job_log, member_list, job_status, jes_spool_read, splunk_explore, dataset_list, dataset_lines, search_code, list_repository_tree, list_pipelines and list_pipeline_jobs only, each once; $usage" >&2
    exit 2
}
case "$TOOLS" in
    *[!a-z_,]*|,*|*,|*,,*) tools_refused ;;
esac
seen=,
for tool in $(printf '%s' "$TOOLS" | tr ',' ' '); do
    case "$tool" in dataset_read|manuals_search|splunk_search|read_file|read_job_log|member_list|job_status|jes_spool_read|splunk_explore|dataset_list|dataset_lines|search_code|list_repository_tree|list_pipelines|list_pipeline_jobs) ;; *) tools_refused ;; esac
    case "$seen" in *",$tool,"*) tools_refused ;; esac
    seen="$seen$tool,"
done
case "$REPEATS" in
    ""|[1-9]|1[0-9]|20) ;;
    *) echo "FAIL: --repeats is 1 to 20; $usage" >&2; exit 2 ;;
esac

case "$MODEL_ID" in
    *[!a-z0-9-]*|-*) echo "FAIL: --model-id is a model's id in the models file; $usage" >&2; exit 2 ;;
esac

resolve_aliases
require_env NAMESPACE
require_kc
KC=${KC:-$(kc)}

set -- python3 -m rosetta.eval.tool_qualification
[ -z "$TOOLS" ] || set -- "$@" --tools "$TOOLS"
[ -z "$REPEATS" ] || set -- "$@" --repeats "$REPEATS"
[ -z "$MODEL_ID" ] || set -- "$@" --model-id "$MODEL_ID"
[ -z "$CALIBRATION" ] || set -- "$@" --calibration

if [ "${AIRGAP_DRYRUN:-0}" = "1" ]; then
    echo "[dryrun] $KC -n $NAMESPACE exec deploy/rag-agent -c agent -- $*"
    exit 0
fi

exec $KC -n "$NAMESPACE" exec deploy/rag-agent -c agent -- "$@"
