"""The limits a site may change: one table, read by the processes and by the deploy check
(docs/deploy.md#limits-file).

A limit is a constant of the code whose right value depends on the site. The operator writes only
the ones to change, in limits.yaml beside the operator file. Each reaches every process that holds
it as an environment variable; a limit left out keeps its default and renders nothing.

An entry of LIMITS is the whole declaration: the file check, the editor's schema, the chart values
and their schema, the example file and the reference table follow from it. A limit that protects an
account from suspension, a security boundary or stored content has its default as its maximum, so
the file cannot raise it, or has no entry. The two on refused names take 0 for no limit, for a
security product that counts for each session itself (docs/deploy.md#zos-no-lists).

It imports nothing of the package and runs under Python 3.9: the bastion loads this file alone
(scripts/airgap/limits_file.py)."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import TypeVar, Union

# Evaluated at import, where the bastion's python3 may be 3.9.
Number = Union[int, float]  # noqa: UP007
Value = Union[int, float, str]  # noqa: UP007  # a str is a size: "10Gi"
_N = TypeVar("_N", int, float)

FILE = "limits.yaml"
# Each reader of limits, by its key in the chart values, and what restarts when one changes. The
# ingest Job's own fields, OpenObserve's and the Deployments' patience are chart fields, not variables of a process.
PODS: Mapping[str, str] = {
    "agent": "rag-agent",
    "openwebui": "rag-openwebui",
    "splunkGateway": "rag-splunk-gateway",
    "gitlabGateway": "rag-gitlab-gateway",
    "zosBridge": "rag-mcp-ftp",
    "openobserve": "openobserve",
    "openobserveVolume": "nothing: the volume grows",
    "ingest": "the next ingest Job",
    "ingestJob": "the next ingest Job",
    "deployments": "nothing: no pod starts again",
    "deploy": "nothing: the deploy scripts read it",
}
# Rendered with the ingest Job, never with the release; and in no chart values at all.
INGEST_PODS = ("ingest", "ingestJob")
SCRIPTS = "deploy"
_WHOLE = re.compile(r"-?(?:0|[1-9][0-9]{0,17})")
_DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,18})?")
SIZE = re.compile(r"([1-9][0-9]{0,5})([MGT])i")
_UNITS = {"M": 2**20, "G": 2**30, "T": 2**40}


def shown(value: Value) -> str:
    if isinstance(value, str):
        return value
    return str(int(value)) if float(value).is_integer() else repr(value)


def amount(value: Value) -> Number:
    """The value as a number to compare: a size in bytes."""
    if not isinstance(value, str):
        return value
    size = SIZE.fullmatch(value)
    if size is None:
        raise ValueError("not a size")
    return int(size[1]) * _UNITS[size[2]]


@dataclass(frozen=True)
class Limit:
    name: str  # group.name, as the file writes it
    # An int makes it a whole-number limit, a str a size; every constant in `owners` holds this value.
    default: Value
    minimum: Value
    maximum: Value
    env: Mapping[str, str]  # each pod that reads it, and the variable it reads there
    owners: tuple[str, ...]  # file:CONSTANT, or file:Class.field
    what: str  # one sentence for the operator
    reached: str  # what a person sees when it is reached
    highest: str  # why the range ends there, and when not to raise it
    moves_with: str = "Nothing."  # what else to look at when it changes
    # Keys of the operator file, with their defaults, of which one must be on for this to do anything.
    needs: Mapping[str, bool] = field(default_factory=dict)
    measured: bool = False  # whether the highest value was run, and not only reasoned

    @property
    def not_raised(self) -> bool:
        return self.maximum == self.default

    def range(self) -> str:
        return f"{shown(self.minimum)} to {shown(self.maximum)}" + (", cannot be raised" if self.not_raised else "")

    def why_not_more(self) -> str:
        return self.highest + ("" if self.measured or self.not_raised else " The highest value is not measured.")

    def form(self) -> str:
        """What a value must be, as a refusal says it."""
        if isinstance(self.default, str):
            return f"a size from {self.range()}, written as a whole number and Mi, Gi or Ti"
        return f"a {'whole ' if isinstance(self.default, int) else ''}number from {self.range()}"

    def parse(self, raw: str) -> Value:
        """A variable's text as the value, or ValueError with a fixed text."""
        value: Value | None = None
        if isinstance(self.default, str):
            value = raw if SIZE.fullmatch(raw) else None
        elif (_WHOLE if isinstance(self.default, int) else _DECIMAL).fullmatch(raw):
            value = int(raw) if isinstance(self.default, int) else float(raw)
        if value is not None and amount(self.minimum) <= amount(value) <= amount(self.maximum):
            return value
        raise ValueError(f"{self.name} ({FILE}) must be {self.form()}")


def _own(name: str, *pods: str) -> dict[str, str]:
    """The variable of a limit that has none yet: LIMIT_ and its name, the same in each pod."""
    return dict.fromkeys(pods, _variable(name))


def _variable(name: str) -> str:
    return "LIMIT_" + name.upper().replace(".", "_")


_TOOLS = {"TOOL_RESEARCH_ENABLED": False}
_ZOS = {"ZOS_READ_ENABLED": False}

# The table, by name.
LIMITS: tuple[Limit, ...] = (
    Limit(
        "chat.kept_citations", 40, 10, 400,
        _own("chat.kept_citations", "agent"),
        ("src/rosetta/agent/chat_compact.py:MAX_CITED",),
        "Manual pages that the summary of a long chat keeps by name.",
        "Nothing is shown. An older page is no longer in the summary, so a later question can lose sight of it.",
        ("A summary of 400 pages is about 80000 characters in the chat and in the prompt; more is a list nobody "
         "reads."),
        ("CHAT_COMPACT_AT_TOKENS: a quarter of it is the room for the whole summary in a prompt. Pages beyond the "
         "default 40 take only what is free there."),
        needs={"CHAT_COMPACT_AT_TOKENS": False},
    ),
    Limit(
        "chat.kept_names_chars", 2000, 500, 20000,
        _own("chat.kept_names_chars", "agent"),
        ("src/rosetta/agent/chat_compact.py:MAX_NAMES_CHARS",),
        "Characters of the names (data sets, jobs, members) that the summary of a long chat keeps.",
        "Nothing is shown. At the default about 90 data set names are kept, the most used and the newest first.",
        ("At 20000 it is about 900 names. A summary is read before every answer, so do not raise it where chats "
         "seldom name things."),
        ("CHAT_COMPACT_AT_TOKENS: a quarter of it is the room for the whole summary in a prompt. Names beyond the "
         "default 2000 characters take only what is free there."),
        needs={"CHAT_COMPACT_AT_TOKENS": False},
    ),
    Limit(
        "chat.message_max_chars", 131072, 1000, 500000,
        {"agent": "CHAT_MAX_BODY_CHARS", "openwebui": "RAG_CHAT_MAX_BODY_CHARS"},
        ("src/rosetta/config.py:Settings.chat_max_body_chars",
         "charts/rosetta/files/openwebui/docs_pipe.py:DEFAULT_MAX_BODY_CHARS",),
        ("Characters of one chat message, a pasted log for example; without CHAT_COMPACT_AT_TOKENS also of the "
         "whole chat."),
        ("\"This message is longer than the documentation service accepts\", with the limit; older messages of a "
         "chat are left out to fit it."),
        ("Each open request holds its text in memory. The proxy in front of Open WebUI takes 8 bytes for each "
         "character (1 MiB at the default): a temporary or an edited chat sends a message more than once, and a "
         "Hebrew character is 2 bytes."),
        ("LLM_MAX_MODEL_LEN: of a message that does not fit the window only the start and the end are used. "
         "REQUEST_MAX_BODY_BYTES must hold 4 bytes for each character."),
        measured=True,
    ),
    Limit(
        "deploy.rollout_wait_s", 0, 0, 7200,
        {"deploy": "ROLLOUT_WAIT_S", "deployments": "ROLLOUT_WAIT_S"},
        ("scripts/airgap/common.sh:ROLLOUT_WAIT_S",),
        ("The least time in seconds that the deploy waits for each workload to become ready. Kubernetes then also "
         "lets a workload stand still for ten times as long before it calls it failed, because the waits follow "
         "each other. 0 keeps both as the release has them (waits of 120 to 990 as shipped)."),
        ("\"rollout of ... did not succeed within ...\", or the same for a gateway: the release is "
         "applied, and the later steps of the deploy did not run."),
        ("Two hours for one workload is a fault, not a slow start. A high value only delays the message of a "
         "deploy that failed."),
    ),
    Limit(
        "generations.wait_s", 3600, 600, 82800,
        {"deploy": "GENERATIONS_TIMEOUT"},
        ("scripts/airgap/generations.sh:GENERATIONS_TIMEOUT",),
        "Seconds that the generations command waits for its Job.",
        "The command stops waiting and reports a failure, although the Job may still be running.",
        ("The Job itself ends after 24 hours. While old data is disposed of the agent is stopped, so this is also "
         "the longest time without answers."),
    ),
    Limit(
        "gitlab.max_read_bytes", 65536, 65536, 1048576,
        _own("gitlab.max_read_bytes", "agent"),
        ("src/rosetta/agent/gitlab_tool.py:MAX_BYTES",),
        "Bytes of one GitLab file or job log that the agent keeps.",
        "The answer says that only part of the text was read; the rest cannot be asked for.",
        ("The GitLab gateway reads at most 1 MiB of a file unless its file says more. Without a large model window "
         "a higher value changes nothing."),
        "backend.max_file_bytes and limits.max_result_bytes of the GitLab gateway file; reads.window_share.",
        needs=_TOOLS,
        measured=True,
    ),
    Limit(
        "guidance.max_kinds", 6, 1, 40,
        _own("guidance.max_kinds", "agent"),
        ("src/rosetta/agent/tool_guidance.py:KINDS_SHOWN_MAX",),
        "Kinds of library of the site map whose library names the model is shown for one question.",
        "Of the further kinds the model sees what they are called and not their libraries. It can still ask for them.",
        "A site map holds at most 40 kinds. Every kind shown is one more line for the model to weigh.",
        needs={"SITE_MAP_FILE": False},
    ),
    Limit(
        "guidance.max_systems", 3, 1, 16,
        _own("guidance.max_systems", "agent"),
        ("src/rosetta/agent/tool_guidance.py:SYSTEMS_SHOWN_MAX",),
        "Systems of the site map that the model is shown when a question names several.",
        "The model is not shown the names of the further systems, so it does not read there by itself.",
        ("Each system adds its own list of names, up to guidance.max_kinds lines. More than 16 systems in one "
         "question is a question to split."),
        "guidance.max_kinds.",
        needs={"SITE_MAP_FILE": False},
    ),
    Limit(
        "ingest.index_build_wait_s", 7200.0, 600.0, 172800.0,
        _own("ingest.index_build_wait_s", "ingest"),
        ("src/rosetta/ingest/publish.py:INDEX_BUILD_WAIT_S",),
        "Seconds that an ingest waits, after everything is stored, for Qdrant to finish its search indexes.",
        ("\"the new generation's indexes were not built in time\": the ingest fails at its end; running it again "
         "continues."),
        "Two days. If Qdrant is stuck, a higher value only hides it.",
        "ingest.job_deadline_s must be longer.",
        needs={"INGEST_DEFER_OPTIMIZERS": True},
    ),
    Limit(
        "ingest.job_deadline_s", 86400, 3600, 604800,
        {"ingestJob": "INGEST_JOB_DEADLINE_S", "deploy": "INGEST_JOB_DEADLINE_S"},
        ("scripts/airgap/common.sh:INGEST_JOB_DEADLINE_S",),
        "Seconds after which the cluster stops an ingest Job.",
        "The Job is Failed with DeadlineExceeded; the release keeps answering from the old data.",
        "One week. A stuck Job holds the ingest volume and the endpoint for that long.",
        "INGEST_TIMEOUT: how long the command waits for the Job.",
    ),
    Limit(
        "ingest.job_retries", 1, 0, 10,
        {"ingestJob": "INGEST_JOB_RETRIES"},
        ("charts/rosetta/templates/ingest-job.yaml:INGEST_JOB_RETRIES",),
        "Times the cluster starts the ingest again after it failed. Finished documents are not embedded again.",
        "The Job is Failed after the last try, and nothing is published.",
        "After ten tries the fault is not a passing one. Every try reads the whole corpus list again.",
        "ingest.job_deadline_s: all tries together must end within it.",
    ),
    Limit(
        "ingest.scan_page_size", 1000, 100, 10000,
        {"ingest": "INGEST_SCAN_PAGE_SIZE"},
        ("src/rosetta/config.py:Settings.ingest_scan_page_size",),
        "Stored passages that an ingest reads from Qdrant in one request, while it checks and copies.",
        "Too high, Qdrant or the ingest runs out of memory, or a read times out. Lower it then.",
        ("One passage is about 56 KB on the wire at 4096 dimensions, so 10000 are about 560 MB for each reader. "
         "Raise it only with memory to spare."),
        "INGEST_SEAL_READERS and INGEST_COPY_STREAMS multiply it, in Qdrant too; INGEST_MEMORY_LIMIT; QDRANT_INGEST_TIMEOUT_S.",
    ),
    Limit(
        "ingest.upsert_streams", 4, 1, 8,
        {"ingest": "INGEST_UPSERT_STREAMS"},
        ("src/rosetta/config.py:Settings.ingest_upsert_streams",),
        "Writes to Qdrant that an ingest has under way at the same time.",
        "Nothing is shown. Lower it when a Qdrant pod runs short of memory during an ingest.",
        ("Each stream holds one batch in the ingest and one write in Qdrant. Where the embedding endpoint is the slow "
         "part, more of them gain nothing."),
    ),
    Limit(
        "openobserve.memory_limit", "2Gi", "512Mi", "32Gi",
        {"openobserve": "OPENOBSERVE_MEMORY_LIMIT"},
        ("charts/rosetta/templates/openobserve-deployment.yaml:OPENOBSERVE_MEMORY_LIMIT",),
        "Memory limit of the OpenObserve pod, which holds logs, metrics and traces.",
        "The pod restarts with OOMKilled and the dashboard is away for a minute.",
        "It counts against the quota of the namespace. 32Gi is more than a pod that keeps 10Gi of data can use.",
    ),
    Limit(
        "openobserve.storage_size", "10Gi", "5Gi", "10Ti",
        {"openobserveVolume": "OPENOBSERVE_STORAGE_SIZE"},
        ("charts/rosetta/values.yaml:openobserve.storage.size",),
        "Size of the volume for logs, metrics and traces. It can only grow.",
        "OpenObserve drops new records without a message, and the dashboard stops at that time.",
        ("It counts against the storage quota. An existing volume grows only if its storage class allows it. It never "
         "shrinks: once the volume has grown, a smaller size, or taking this line out, makes the deploy fail."),
        "OPENOBSERVE_RETENTION_DAYS and tracing.sample_ratio.",
    ),
    Limit(
        "plan.excerpt_chars", 1000, 300, 8000,
        _own("plan.excerpt_chars", "agent"),
        ("src/rosetta/agent/answer_tools.py:PLAN_EXCERPT_CHARS",),
        "Characters of each manual excerpt that the model sees while it chooses the next read.",
        "Nothing is shown. The model sees only a part of a longer excerpt, so it can miss a name in the rest.",
        ("An excerpt is seldom longer than 8000 characters. Every planning call reads all of it again, so each "
         "step becomes slower."),
        "plan.excerpts multiplies it; LLM_MAX_MODEL_LEN.",
        needs=_TOOLS,
    ),
    Limit(
        "plan.excerpts", 8, 8, 64,
        _own("plan.excerpts", "agent"),
        ("src/rosetta/agent/answer_tools.py:PLAN_MAX_EXCERPTS",),
        "Manual excerpts that the model sees while it chooses the next read.",
        "Nothing is shown. The model chooses without the further excerpts; the answer can still use them.",
        ("64 excerpts of 1000 characters are about 18000 tokens, and every planning call reads all of them again, "
         "so each step becomes slower."),
        "ANSWER_HIT_LIMIT: there are no more excerpts than it gives. plan.excerpt_chars multiplies it.",
        needs=_TOOLS,
    ),
    Limit(
        "reads.planner_chars", 4000, 2000, 60000,
        _own("reads.planner_chars", "agent"),
        ("src/rosetta/agent/answer_tools.py:PLAN_OBSERVATION_CHARS",),
        "Characters of each live read that the model sees while it chooses the next read.",
        ("Nothing is shown. The model sees only a part of a longer result, so it can miss a name in the rest. Of a "
         "GitLab search or list only the rows that fit are taken, and the model can ask for the next ones. How much "
         "of the result the answer uses is a limit of its own, reads.window_share."),
        ("With 12 reads 60000 characters each are about 200000 tokens. Every planning call reads all of it again, "
         "so each step becomes slower."),
        ("TOOL_RESEARCH_LISTING_ROWS: a member list is cut to the smaller of the two, at about 60 characters a "
         "row."),
        needs=_TOOLS,
    ),
    Limit(
        "reads.window_share", 0.25, 0.1, 0.6,
        _own("reads.window_share", "agent"),
        ("src/rosetta/agent/live_state.py:ZOS_WINDOW_SHARE",),
        "Part of the model's free window that all live reads of one answer share.",
        "The answer says of a read that only part of it was used, or that it was left out for space.",
        ("A long question may take half of the window, so above 0.6 nothing is left for the manuals. Raise it for "
         "deep reads of members, not for ordinary questions."),
        "LLM_MAX_MODEL_LEN. It bounds zos.max_read_bytes, gitlab.max_read_bytes and splunk.max_result_bytes.",
        needs={**_TOOLS, **_ZOS},
    ),
    Limit(
        "rerank.passage_chars", 3000, 1000, 10000,
        _own("rerank.passage_chars", "agent"),
        ("src/rosetta/retrieve/rerank.py:RERANK_PASSAGE_MAX_CHARS",),
        ("Characters of each passage that the reranker is given; a passage it refuses is sent once more at two "
         "thirds."),
        "Nothing is shown. A fact later in a passage does not count for the order of the results.",
        ("A stored passage has at most 8191 bytes, so 10000 characters hold any of them whole. A Hebrew or a listing "
         "token is about 1.2 characters: 3000 characters need a reranker window of 2500 tokens. A passage beyond "
         "the window is refused or cut there."),
        "The window of the served reranker, RERANK_BATCH_SIZE and RERANK_TIMEOUT_S.",
        needs={"RERANK_ENABLED": False},
    ),
    Limit(
        "search.embed_wait_s", 10.0, 1.0, 60.0,
        {"agent": "HEALTH_EMBED_TIMEOUT_S"},
        ("src/rosetta/config.py:Settings.health_embed_timeout_s",),
        ("Seconds after which an embedding endpoint that has not answered counts as away. With "
         "WORD_SEARCH_FALLBACK_ENABLED on it is the wait of each question and of the readiness check; with it off, of "
         "the readiness check alone."),
        ("With the fallback on: \"At least one search for this answer could use only the words of the question\", and the "
         "pod stays ready. With it off: three readiness checks in a row that fail take the pod out of service."),
        ("After a minute the user has gone. The readiness check ends after 11 seconds in all, so with the fallback off "
         "a value above 10 changes nothing."),
        "WORD_SEARCH_FALLBACK_ENABLED.",
    ),
    Limit(
        "search.message_identifiers", 12, 12, 100,
        _own("search.message_identifiers", "agent"),
        ("src/rosetta/agent/user_message.py:MAX_DERIVED_IDENTIFIERS",),
        "Message ids, abend codes and member names of a pasted log that are searched in the manuals.",
        ("Nothing is shown. Names beyond this number are not searched. Message ids are taken first, then abend codes, "
         "then member names."),
        ("The searched text is cut to EMBED_MAX_INPUT_CHARS and 100 names fit it. Many names in one search make "
         "each of them weaker: ask in two questions instead."),
        "ANSWER_HIT_LIMIT: more names need more excerpts.",
    ),
    Limit(
        "search.qdrant_timeout_s", 30, 5, 120,
        {"agent": "QDRANT_TIMEOUT_S"},
        ("src/rosetta/config.py:Settings.qdrant_timeout_s",),
        "Seconds that the agent waits for one search in Qdrant.",
        "\"search failed\", or an answer without excerpts.",
        ("A search that needs two minutes is a fault of Qdrant, not a slow one. It must end before the answer's "
         "own deadline."),
        "REQUEST_DEADLINE_S and, with research mode, its stage budget.",
    ),
    Limit(
        "splunk.max_result_bytes", 65536, 65536, 1048576,
        _own("splunk.max_result_bytes", "agent"),
        ("src/rosetta/agent/splunk_tool.py:MAX_BYTES",),
        "Bytes of one Splunk result that the agent keeps.",
        "The answer says that rows were left out.",
        ("1000 rows of 1000 bytes are 1 MiB. Without a large model window a higher value changes nothing."),
        "limits.max_result_bytes of the Splunk gateway file; reads.window_share.",
        needs=_TOOLS,
        measured=True,
    ),
    Limit(
        "splunk.max_rows", 200, 50, 1000,
        _own("splunk.max_rows", "agent"),
        ("src/rosetta/agent/splunk_tool.py:MAX_ROWS",),
        "Rows of one Splunk result that the agent keeps.",
        "The answer says that rows were left out.",
        "The Splunk gateway takes at most 1000 rows. A search that counts gives a better answer than more rows.",
        "backend.max_rows and limits.max_rows of the Splunk gateway file; splunk.max_result_bytes.",
        needs=_TOOLS,
        measured=True,
    ),
    Limit(
        "splunk.max_templates", 12, 1, 200,
        {"agent": "TOOL_RESEARCH_MAX_SPLUNK_TEMPLATES", "splunkGateway": "TOOL_RESEARCH_MAX_SPLUNK_TEMPLATES"},
        ("src/rosetta/config.py:Settings.tool_research_max_splunk_templates",
         "src/rosetta/gateways/splunk_file.py:AGENT_TEMPLATES_DEFAULT",),
        "Search templates of the Splunk gateway file that may be offered to the agent.",
        "The Splunk gateway refuses its file and does not start.",
        ("Every planning call names every offered template: those that fit the question best in whole, the others "
         "shortened. With many similar templates the model chooses the wrong one more often."),
        "LLM_MAX_MODEL_LEN.",
        needs=_TOOLS,
    ),
    Limit(
        "tracing.sample_ratio", 1.0, 0.0, 1.0,
        {"agent": "OTEL_SAMPLE_RATIO", "splunkGateway": "OTEL_SAMPLE_RATIO", "gitlabGateway": "OTEL_SAMPLE_RATIO", "zosBridge": "OTEL_SAMPLE_RATIO", "ingest": "OTEL_SAMPLE_RATIO"},
        ("src/rosetta/config.py:Settings.otel_sample_ratio",
         "src/rosetta/mcp/server.py:SAMPLE_RATIO",),
        "Part of the requests of which a trace is stored; 1 is all, 0 none.",
        "A question whose trace you look for was not stored.",
        "1 is all of them. Lower it only when the volume of OpenObserve fills; logs and metrics stay complete.",
        "openobserve.storage_size and OPENOBSERVE_RETENTION_DAYS.",
    ),
    Limit(
        "zos.max_listing_lines", 10000, 1000, 50000,
        {"zosBridge": "MCP_FTP_LISTING_MAX_LINES"},
        ("src/rosetta/mcp/directory.py:LISTING_MAX_LINES",),
        "Lines the z/OS bridge reads of one library's directory, one for each member, or of one data set list, one for each name.",
        ("The model is told that the bridge stopped reading after this many lines, so members or names may be missing. "
         "The answer says that only part of the list was used."),
        "50000 lines are about 4 MB in the bridge, about 70 MB over z/OSMF. The list must still arrive within the time of one z/OS call.",
        "ZOWE_MCP_TIMEOUT_S.",
        needs=_ZOS,
    ),
    Limit(
        "zos.max_log_scan_bytes", 16777216, 1048576, 67108864,
        {"zosBridge": "MCP_FTP_SPOOL_STREAM_MAX_BYTES"},
        ("src/rosetta/mcp/bridge.py:FTPConfig.spool_stream_max_bytes",),
        ("Bytes of one job log that the z/OS bridge reads through to find its end, and of one data set that "
         "dataset_lines looks through."),
        ("Of a longer log only the start is shown; of a longer data set the lines after that are not looked at. "
         "The answer says so."),
        ("The bridge reads for a part of ZOWE_MCP_TIMEOUT_S (8 seconds at its default), so on most lines a higher "
         "value alone changes nothing. Every byte is read from z/OS each time."),
        needs=_ZOS,
        moves_with="`ZOWE_MCP_TIMEOUT_S`: the bridge reads for a part of that time.",
        measured=True,
    ),
    Limit(
        "zos.max_read_bytes", 262144, 65536, 950000,
        {"agent": "ZOWE_MCP_MAX_BYTES", "zosBridge": "MCP_FTP_MAX_BYTES"},
        ("src/rosetta/config.py:Settings.zowe_mcp_max_bytes",
         "src/rosetta/mcp/bridge.py:FTPConfig.max_bytes",),
        "Bytes of one z/OS member, data set or job log that is read.",
        "The answer says that only part of the text was read; the rest can be asked for only with dataset_lines.",
        ("The agent takes at most 1000000 bytes with the frame around the text. Without a large model window a "
         "higher value changes nothing."),
        "reads.window_share.",
        needs=_ZOS,
        measured=True,
    ),
    Limit(
        "zos.max_refused_names", 12, 0, 12,
        _own("zos.max_refused_names", "zosBridge"),
        ("src/rosetta/mcp/refused_names.py:BRIDGE_MAX",),
        ("Names that z/OS may refuse for all users together in 15 minutes, where the security product decides what "
         "may be read. 0 is no limit; docs/deploy.md#zos-no-lists says when to set it."),
        "\"too many names were refused\": z/OS reads stop for up to 15 minutes, for everybody.",
        ("It protects the shared z/OS user from being suspended. Keep it below the number of violations at which "
         "your security product acts."),
        "zos.max_refused_names_per_person must not be higher, so for no limit both are 0.",
        needs=_ZOS,
    ),
    Limit(
        "zos.max_refused_names_per_person", 4, 0, 4,
        _own("zos.max_refused_names_per_person", "zosBridge"),
        ("src/rosetta/mcp/refused_names.py:CALLER_MAX",),
        "The same for one user. 0 is no limit.",
        "\"too many names were refused\", for that user only.",
        "It protects the shared z/OS user from being suspended.",
        "zos.max_refused_names.",
        needs=_ZOS,
    ),
)
BY_NAME: Mapping[str, Limit] = {entry.name: entry for entry in LIMITS}


@dataclass(frozen=True)
class Rule:
    """What must hold between limits, and between them and keys of the operator file (each with the
    default a deploy gives it, a size in bytes, a switch as 0 or 1). Judged only when one of
    `limits` is changed, so a site without the file is never refused; `always` is for a key whose
    value today's release would refuse. `check` takes the values by name and says what is wrong, or "".
    The deploy check judges every rule; the processes in `pods`, which hold every value of it, judge
    it again at start. With `warns` it refuses nothing: airgap:validate prints it."""

    limits: tuple[str, ...]
    check: Callable[[Mapping[str, Number]], str]
    keys: Mapping[str, Number] = field(default_factory=dict)
    reads: tuple[str, ...] = ()  # limits it needs and is not judged for
    pods: tuple[str, ...] = ()
    warns: bool = False
    always: bool = False


_CHARS_PER_TOKEN = 3.5
# What the release gives a file of a gateway that leaves the field out; limits_file.py reads the
# site's files, and a test holds these against the gateways.
SPLUNK_FILE = "SPLUNK_GATEWAY_CONFIG_FILE"
GITLAB_FILE = "GITLAB_GATEWAY_CONFIG_FILE"
GATEWAY_FIELDS: Mapping[str, Number] = {
    f"{SPLUNK_FILE} limits.max_rows": 200, f"{SPLUNK_FILE} backend.max_rows": 100,
    f"{SPLUNK_FILE} limits.max_result_bytes": 65536,
    f"{GITLAB_FILE} limits.max_result_bytes": 131072, f"{GITLAB_FILE} backend.max_file_bytes": 1048576,
}


def _planning_fits(values: Mapping[str, Number]) -> str:
    reads = min(values["TOOL_RESEARCH_MAX_SOURCE_CALLS"], values["TOOL_RESEARCH_MAX_ZOS_CALLS"]
                + values["TOOL_RESEARCH_MAX_SPLUNK_CALLS"] + values["TOOL_RESEARCH_MAX_GITLAB_CALLS"])
    most = int(values["LLM_MAX_MODEL_LEN"] * _CHARS_PER_TOKEN / 2)
    if values["plan.excerpts"] * values["plan.excerpt_chars"] + reads * values["reads.planner_chars"] <= most:
        return ""
    return (f"plan.excerpts times plan.excerpt_chars, and reads.planner_chars for each of the {shown(reads)} live reads "
            f"one answer may make, are together more than {most} characters, half of the model's window "
            "(LLM_MAX_MODEL_LEN); lower one of them")


def _listing_rows_fit(values: Mapping[str, Number]) -> str:
    if values["TOOL_RESEARCH_LISTING_ROWS"] * 60 <= values["reads.planner_chars"]:
        return ""
    return "a member list of TOOL_RESEARCH_LISTING_ROWS rows, at about 60 characters each, is cut to this limit"


def _share_holds(name: str) -> Callable[[Mapping[str, Number]], str]:
    def check(values: Mapping[str, Number]) -> str:
        if values[name] <= values["LLM_MAX_MODEL_LEN"] * values["reads.window_share"] * _CHARS_PER_TOKEN:
            return ""
        return ("one such read is larger than the part of the model's window that all live reads of an answer share, so "
                "its end is cut all the same; raise reads.window_share or LLM_MAX_MODEL_LEN for it to have its effect")
    return check


def _source_gives(name: str, *fields: str) -> Callable[[Mapping[str, Number]], str]:
    def check(values: Mapping[str, Number]) -> str:
        lower = [one for one in fields if values[one] < values[name]]
        return f"the gateway gives less, so this has no effect above it: raise {' and '.join(lower)} too" if lower else ""
    return check


def _below(name: str, key: str, why: str, *, unset: bool = False) -> Callable[[Mapping[str, Number]], str]:
    """`name` stays below `key`, where a 0 of that key means none when `unset`."""
    return lambda values: "" if values[name] < values[key] or (unset and not values[key]) else why


def _refusals_fit(values: Mapping[str, Number]) -> str:
    person, everybody = (values[name] or float("inf") for name in ("zos.max_refused_names_per_person", "zos.max_refused_names"))
    if person <= everybody:
        return ""
    return "zos.max_refused_names_per_person must not be higher than zos.max_refused_names, where 0 is no limit"


def _launcher_waits(values: Mapping[str, Number]) -> str:
    if not values["INGEST_TIMEOUT"] or values["INGEST_TIMEOUT"] >= values["ingest.job_deadline_s"]:
        return ""
    return ("the ingest command stops waiting after INGEST_TIMEOUT, while the Job may run on until this limit; raise "
            "INGEST_TIMEOUT to it")


def _pages_fit(values: Mapping[str, Number]) -> str:
    readers = max(values["INGEST_SEAL_READERS"], values["INGEST_COPY_STREAMS"])
    if values["ingest.scan_page_size"] * 56 * 1024 * readers * 2 <= values["INGEST_MEMORY_LIMIT"]:
        return ""
    return ("pages of this size, for INGEST_SEAL_READERS or INGEST_COPY_STREAMS readers at once, take more than half of "
            "INGEST_MEMORY_LIMIT; the ingest may run out of memory")


def _streams_hold_pages(values: Mapping[str, Number]) -> str:
    streams, page = values["INGEST_COPY_STREAMS"], values["ingest.scan_page_size"]
    if streams <= 1 or page <= amount(BY_NAME["ingest.scan_page_size"].default):
        return ""
    return (f"each of the {shown(streams)} INGEST_COPY_STREAMS reads such a page at the same time, together about "
            f"{int(streams * page * 56 / 1024)} MiB in the ingest and as much again in Qdrant; watch the memory of both")


def _summary_has_room(values: Mapping[str, Number]) -> str:
    """By the summary's own price: a token for each character of a name, 60 for a page, 4000 for its words and reads."""
    names, pages = values["chat.kept_names_chars"], values["chat.kept_citations"]
    raised = names > amount(BY_NAME["chat.kept_names_chars"].default) or pages > amount(BY_NAME["chat.kept_citations"].default)
    room = values["CHAT_COMPACT_AT_TOKENS"] / 4
    if not raised or not room or names + 60 * pages + 4000 <= room:
        return ""
    return (f"the summary of a long chat gets a quarter of CHAT_COMPACT_AT_TOKENS in a prompt, here {int(room)} tokens, "
            "which cannot hold all that chat.kept_names_chars and chat.kept_citations allow: what goes beyond their "
            "defaults is then shown only in part. Raise CHAT_COMPACT_AT_TOKENS, or lower one of them")


def _body_holds_message(values: Mapping[str, Number]) -> str:
    if 4 * values["chat.message_max_chars"] <= values["REQUEST_MAX_BODY_BYTES"]:
        return ""
    return "REQUEST_MAX_BODY_BYTES must be at least 4 bytes for each character of a message: raise it, or lower this limit"


# /healthz ends after this many seconds in all (agent/app.py HEALTHZ_TIMEOUT_S; a test holds them equal).
READINESS_ENDS_S = 11
# The wait for the vector of a question while the word-search fallback is off (Settings.embed_timeout_s, no key).
_EMBED_TIMEOUT_S = 60


def _only_the_check_waits(values: Mapping[str, Number]) -> str:
    wait, usual = values["search.embed_wait_s"], amount(BY_NAME["search.embed_wait_s"].default)
    if values["WORD_SEARCH_FALLBACK_ENABLED"] or wait == usual:
        return ""
    alone = "WORD_SEARCH_FALLBACK_ENABLED is off, so this is the wait of the readiness check alone"
    if wait > usual:
        return f"{alone}, which ends after {READINESS_ENDS_S} seconds in all: a value above {shown(usual)} changes nothing"
    return (f"{alone}: an embedding endpoint that takes longer than this puts the agent out of service, although it "
            "could still answer")


def _a_turn_holds_its_waits(values: Mapping[str, Number]) -> str:
    waits = {"Qdrant": values["search.qdrant_timeout_s"],
             "the embedding endpoint": (values["search.embed_wait_s"] if values["WORD_SEARCH_FALLBACK_ENABLED"]
                                        else _EMBED_TIMEOUT_S)}
    if values["RERANK_ENABLED"]:
        waits["the reranker"] = values["RERANK_TIMEOUT_S"]
    if values["TOOL_RESEARCH_ENABLED"] and not values["TOOL_RESEARCH_DEADLINE_S"]:
        waits["the live reads"] = values["TOOL_RESEARCH_STAGE_BUDGET_S"]
    if not values["REQUEST_DEADLINE_S"] or sum(waits.values()) < values["REQUEST_DEADLINE_S"]:
        return ""
    return (f"the longest waits of one answer for {', '.join(waits)} are together {shown(sum(waits.values()))} seconds, "
            "not less than REQUEST_DEADLINE_S: an answer that meets all of them ends with an error")


def _the_job_holds_its_waits(values: Mapping[str, Number]) -> str:
    if (not values["INGEST_SWAP_INDEX_WAIT_S"]
            or values["ingest.index_build_wait_s"] + values["INGEST_SWAP_INDEX_WAIT_S"] < values["ingest.job_deadline_s"]):
        return ""
    return ("ingest.index_build_wait_s and INGEST_SWAP_INDEX_WAIT_S are together not less than ingest.job_deadline_s: "
            "the cluster can stop the Job in the second wait")


def _records_fit(values: Mapping[str, Number]) -> str:
    days = values["OPENOBSERVE_RETENTION_DAYS"] * values["tracing.sample_ratio"]
    if days * 10 * 2**30 <= 14 * values["openobserve.storage_size"]:
        return ""
    return ("OPENOBSERVE_RETENTION_DAYS keeps more days for this volume than the release's 14 days in 10Gi; a full volume "
            "drops new records without a message, so watch how full it is")


def _reads_reachable(values: Mapping[str, Number]) -> str:
    """The keys of one answer's live reads against each other; step 0 may read before the first step."""
    steps = values["TOOL_RESEARCH_MAX_STEPS"] * values["TOOL_RESEARCH_READS_PER_STEP"] + 1
    said = []
    for key in _SOURCE_CALLS:
        if values[key] > values["TOOL_RESEARCH_MAX_SOURCE_CALLS"]:
            said.append(f"{key} is above TOOL_RESEARCH_MAX_SOURCE_CALLS, the reads of all sources together, which ends "
                        "the reads first: raise that too")
        elif values[key] > steps:
            said.append(f"{key} is above what TOOL_RESEARCH_MAX_STEPS times TOOL_RESEARCH_READS_PER_STEP lets one answer "
                        "read: raise one of them too")
    return "; ".join(said)


_WINDOW: Mapping[str, Number] = {"LLM_MAX_MODEL_LEN": 262144}
_SOURCE_CALLS: Mapping[str, Number] = {
    "TOOL_RESEARCH_MAX_ZOS_CALLS": 2, "TOOL_RESEARCH_MAX_SPLUNK_CALLS": 2, "TOOL_RESEARCH_MAX_GITLAB_CALLS": 2}
RULES: tuple[Rule, ...] = (
    Rule(("plan.excerpts", "plan.excerpt_chars", "reads.planner_chars"), _planning_fits,
         {**_WINDOW, **_SOURCE_CALLS, "TOOL_RESEARCH_MAX_SOURCE_CALLS": 12}, pods=("agent",)),
    # The agent does not judge the next two: a tool's own time-out never decides whether it starts (ADR-0017 D2).
    Rule(("search.qdrant_timeout_s",), _below(
        "search.qdrant_timeout_s", "REQUEST_DEADLINE_S", "it must be below REQUEST_DEADLINE_S, the time of one whole answer",
        unset=True), {"REQUEST_DEADLINE_S": 270}),
    Rule(("search.embed_wait_s",), _below(
        "search.embed_wait_s", "REQUEST_DEADLINE_S", "it must be below REQUEST_DEADLINE_S, the time of one whole answer",
        unset=True), {"REQUEST_DEADLINE_S": 270}),
    Rule(("chat.message_max_chars",), _body_holds_message, {"REQUEST_MAX_BODY_BYTES": 25165824},
         pods=("agent",)),
    Rule(("zos.max_refused_names", "zos.max_refused_names_per_person"), _refusals_fit, pods=("zosBridge",)),
    Rule(("ingest.index_build_wait_s", "ingest.job_deadline_s"), _below(
        "ingest.index_build_wait_s", "ingest.job_deadline_s",
        "ingest.index_build_wait_s must be below ingest.job_deadline_s: the cluster would stop the Job while it waits")),
    Rule(("ingest.job_deadline_s",), _below(
        "INGEST_SWAP_INDEX_WAIT_S", "ingest.job_deadline_s",
        "INGEST_SWAP_INDEX_WAIT_S must be below ingest.job_deadline_s: the cluster would stop the Job while it waits"),
         {"INGEST_SWAP_INDEX_WAIT_S": 0}, always=True),
    Rule((), _reads_reachable, {**_SOURCE_CALLS, "TOOL_RESEARCH_MAX_SOURCE_CALLS": 12, "TOOL_RESEARCH_MAX_STEPS": 6,
                                "TOOL_RESEARCH_READS_PER_STEP": 1}, warns=True, always=True),
    Rule(("reads.planner_chars",), _listing_rows_fit, {"TOOL_RESEARCH_LISTING_ROWS": 50}, warns=True),
    *(Rule((name,), _share_holds(name), _WINDOW, reads=("reads.window_share",), warns=True)
      for name in ("zos.max_read_bytes", "gitlab.max_read_bytes", "splunk.max_result_bytes")),
    *(Rule((name,), _source_gives(name, *fields), {one: GATEWAY_FIELDS[one] for one in fields}, warns=True)
      for name, fields in (
          ("splunk.max_rows", (f"{SPLUNK_FILE} limits.max_rows", f"{SPLUNK_FILE} backend.max_rows")),
          ("splunk.max_result_bytes", (f"{SPLUNK_FILE} limits.max_result_bytes",)),
          ("gitlab.max_read_bytes", (f"{GITLAB_FILE} limits.max_result_bytes", f"{GITLAB_FILE} backend.max_file_bytes")))),
    Rule(("search.embed_wait_s",), _only_the_check_waits, {"WORD_SEARCH_FALLBACK_ENABLED": 0}, warns=True),
    Rule(("search.qdrant_timeout_s", "search.embed_wait_s"), _a_turn_holds_its_waits, {
        "REQUEST_DEADLINE_S": 270, "WORD_SEARCH_FALLBACK_ENABLED": 0, "RERANK_ENABLED": 0, "RERANK_TIMEOUT_S": 5,
        "TOOL_RESEARCH_ENABLED": 0, "TOOL_RESEARCH_STAGE_BUDGET_S": 20, "TOOL_RESEARCH_DEADLINE_S": 0}, warns=True),
    Rule(("ingest.index_build_wait_s", "ingest.job_deadline_s"), _the_job_holds_its_waits,
         {"INGEST_SWAP_INDEX_WAIT_S": 0}, warns=True),
    Rule(("chat.kept_names_chars", "chat.kept_citations"), _summary_has_room, {"CHAT_COMPACT_AT_TOKENS": 0}, warns=True),
    Rule(("ingest.job_deadline_s",), _launcher_waits, {"INGEST_TIMEOUT": 0}, warns=True),
    Rule(("ingest.scan_page_size",), _streams_hold_pages, {"INGEST_COPY_STREAMS": 1}, warns=True),
    Rule(("ingest.scan_page_size",), _pages_fit, {"INGEST_SEAL_READERS": 1, "INGEST_COPY_STREAMS": 1,
                                                  "INGEST_MEMORY_LIMIT": 32 * 2**30}, warns=True),
    Rule(("openobserve.storage_size", "tracing.sample_ratio"), _records_fit, {"OPENOBSERVE_RETENTION_DAYS": 14}, warns=True),
)


def broken(value: Callable[[str], Union[Number, None]], *, pod: str = "",  # noqa: UP007
           warns: bool = False) -> Iterator[tuple[str, str]]:
    """(limit or key name, what is wrong) for each rule that does not hold, of those `pod` judges or
    of all. `value` gives a limit or a key by name, None where it keeps its default."""
    for rule in RULES:
        if rule.warns is not warns or (pod and pod not in rule.pods):
            continue
        defaults = {**{name: amount(BY_NAME[name].default) for name in (*rule.limits, *rule.reads)}, **rule.keys}
        given = {name: value(name) for name in defaults}
        changed = [name for name in rule.limits if given[name] not in (None, defaults[name])]
        if changed or rule.always:
            said = rule.check({name: defaults[name] if known is None else known for name, known in given.items()})
            if said:
                yield (changed or list(rule.keys))[0], said
    for entry in LIMITS if warns else ():
        # What no switch of the operator file turns on does nothing, whatever its value.
        if entry.needs and value(entry.name) not in (None, amount(entry.default)) and not any(
                default if (on := value(key)) is None else on for key, default in entry.needs.items()):
            yield entry.name, f"it has no effect while {' and '.join(entry.needs)} {'is' if len(entry.needs) == 1 else 'are'} off or not set"


def held(name: str, default: _N) -> _N:  # noqa: UP047 - type parameters need Python 3.12
    """The value of a limit that is a constant of the code, at the constant itself:
    `MAX_ROWS: Final = limits.held("splunk.max_rows", 200)`. Read once, when the process starts; a value
    the deploy check would have refused ends the process with a fixed text."""
    raw = os.environ.get(_variable(name), "")
    entry = BY_NAME[name]
    return type(default)(entry.parse(raw)) if raw else default


def read(name: str, pod: str, environ: Mapping[str, str]) -> Value:
    """One limit as this process holds it; ValueError with a fixed text on a value it does not take."""
    entry = BY_NAME[name]
    raw = environ.get(entry.env[pod], "")
    return entry.parse(raw) if raw else entry.default


def changed(pod: str, environ: Mapping[str, str]) -> dict[str, Value]:
    """The limits of this process that are away from their default. ValueError with a fixed text on
    one that does not hold with the others; a rule with operator keys is its caller's to judge. A
    variable that is older than this table (no LIMIT_ name) keeps the range of its own reader."""
    values: dict[str, Value] = {}
    for entry in LIMITS:
        if pod in entry.env:
            raw = environ.get(entry.env[pod], "")
            try:
                values[entry.name] = read(entry.name, pod, environ)
            except ValueError:
                if entry.env[pod] == _variable(entry.name):
                    raise
                values[entry.name] = raw
    for rule in RULES:
        if pod in rule.pods and not rule.keys and (
                said := rule.check({name: amount(values[name]) for name in rule.limits})):
            raise ValueError(f"{rule.limits[0]} ({FILE}): {said}")
    return {name: value for name, value in values.items() if value != BY_NAME[name].default}


def startup_line(pod: str, environ: Mapping[str, str]) -> str:
    """The one log line of a process at start: the names of its changed limits, never a value. ""
    without one, so a site without the file logs what it did."""
    names = list(changed(pod, environ))
    return json.dumps({"action": "limits_changed", "limits": names}) if names else ""
