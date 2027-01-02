"""Environment configuration from env / airgap.env (docs/agent.md, settings catalog).

Fail fast: DENSE_DIM before vLLM-mode Qdrant/embed calls, EMBED_MODEL/EMBED_BASE_URL before
vLLM embeddings, LLM_MODEL_REASONING before /v1/answer. EMBED_MODE=hash is CI/dev only.
"""

import contextlib
import functools
import math
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Literal, NewType, cast, get_args, get_origin
from urllib.parse import urlsplit

import httpx2
from opentelemetry import propagate
from pydantic import (
    Field,
    PrivateAttr,
    TypeAdapter,
    ValidationInfo,
    ValidatorFunctionWrapHandler,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from rosetta import limits
from rosetta.levels import depth_effort
from rosetta.manual_access_file import load_json as load_manual_access
from rosetta.model_args import EffortTransport, ModelRequestArgs, parse_body_fields
from rosetta.retrieve.hebrew import DEFAULT_PREFIXES as HEBREW_DEFAULT_PREFIXES
from rosetta.retrieve.hebrew import PREFIX_LIST_PATTERN as HEBREW_PREFIX_LIST_PATTERN
from rosetta.retrieve.screen import HEBREW_TRAPS_DEFAULT
from rosetta.site_map import SiteMap
from rosetta.site_map import load_json as load_site_map
from rosetta.tool_names import (
    FILE_TOOLS,
    JAVA_TOOL,
    MAP_TOOL,
    PROGRAM_TOOL,
    SOURCES,
    ZOS_TOOLS,
    listed,
    of,
)
from rosetta.zos_names import MVS_DSN_MAX, MVS_NAME_RE, spool_dds
from rosetta.zos_systems import ZosSystems
from rosetta.zos_systems import load as load_zos_systems

# Fixed hash-embedder dimension so CI never depends on the site's DENSE_DIM.
HASH_EMBED_DIM = 256

# Qdrant closes idle keep-alive sockets after 5 s (pinned v1.19.2 default, measured
# 4.5-5.0 s); the client expires them earlier so it never reuses a closed socket.
QDRANT_SERVER_KEEPALIVE_S = 5.0
QDRANT_CLIENT_KEEPALIVE_EXPIRY_S = 2.0


# The agent's Qdrant client asks for uncompressed answers (agent/app.py); the ingest process's
# clients do with INGEST_UNCOMPRESSED_READS (docs/ingest.md#uncompressed-reads).
QDRANT_UNCOMPRESSED_HEADERS = {"Accept-Encoding": "identity"}


def qdrant_pool_limits(url: str) -> httpx2.Limits:
    """Sync Qdrant client limits: qdrant-client's defaults (no keep-alive on loopback,
    100/20 elsewhere) with idle expiry QDRANT_CLIENT_KEEPALIVE_EXPIRY_S."""
    if urlsplit(url).hostname in ("localhost", "127.0.0.1"):
        return httpx2.Limits(
            max_connections=None,
            max_keepalive_connections=0,
            keepalive_expiry=QDRANT_CLIENT_KEEPALIVE_EXPIRY_S,
        )
    return httpx2.Limits(
        max_connections=100,
        max_keepalive_connections=20,
        keepalive_expiry=QDRANT_CLIENT_KEEPALIVE_EXPIRY_S,
    )

# Ascending effort vocabulary; LLM_REASONING_EFFORTS declares the served subset.
ReasoningEffort = Literal["low", "medium", "high", "xhigh"]
REASONING_EFFORTS: tuple[ReasoningEffort, ...] = get_args(ReasoningEffort)
# TOOL_RESEARCH_PLAN_EFFORT: "lowest" is the lowest effort LLM_REASONING_EFFORTS lists, resolved
# at start-up (Settings.tool_research_plan_effort_resolved); any other word is that effort.
PlanEffort = Literal["lowest", "low", "medium", "high", "xhigh"]
# LLM_REASONING_EFFORT_THOROUGH: "highest" is the highest effort LLM_REASONING_EFFORTS lists.
ThoroughEffort = Literal["highest", "low", "medium", "high", "xhigh"]
SplitMerge = Literal["by_document", "by_evidence"]
# Where the parts of the answer prompt stand (answer.order_prompt_blocks).
PromptOrder = Literal["retrieval", "stable_cache", "chat_first"]
# The closed table of tools the tool-research stage can offer and the source each belongs to
# (tool_names.py). Start-up guards are per source, so a tool of a source that has them is covered by them.
TOOL_RESEARCH_TOOL_SOURCES: Mapping[str, str] = SOURCES
TOOL_RESEARCH_TOOL_NAMES: tuple[str, ...] = tuple(SOURCES)
# The tools the site qualification command has scenarios for (ADR-0017 D8, D10): only these may
# be listed. Equal to the tools the command's rows name (test-pinned).
TOOL_RESEARCH_QUALIFIED_TOOLS: tuple[str, ...] = TOOL_RESEARCH_TOOL_NAMES
# LLM_TOOLS: the names above, comma-separated, or none (the registry's pattern, test-pinned).
MODEL_TOOLS_PATTERN = f"^(?:|none|(?:{'|'.join(TOOL_RESEARCH_QUALIFIED_TOOLS)})(?:,(?:{'|'.join(TOOL_RESEARCH_QUALIFIED_TOOLS)}))*)$"
# Exclusive ceiling of the mode's operation deadline (ADR-0017 D6, interim rule): it stays
# strictly below the route timeout (chart route.timeoutSeconds; test-pinned).
TOOL_RESEARCH_DEADLINE_CEILING_S: float = 300.0
# With the paced check recorded the interim rule is lifted (decided 2026-12-10) and the bound
# is the route timeout's; the agent never sees the route, so it holds the route's own ceiling
# (chart route.timeoutSeconds, ROUTE_TIMEOUT_S: at most 3600). Validate, deploy and the chart
# hold the deadline below the route itself.
TOOL_RESEARCH_DEADLINE_LIFTED_CEILING_S: float = 3600.0
# Chat auto-compact: the lowest threshold (under it the system text, the excerpts and one exchange
# leave no chat to keep), and the characters one token can hold at most, which bound a chat of the
# threshold's size.
CHAT_COMPACT_MIN_TOKENS = 32_000
CHAT_COMPACT_CHARS_PER_TOKEN = 8

_TOOL_RESEARCH_DEADLINE_LIFTED: TypeAdapter[float] = TypeAdapter(
    Annotated[float, Field(ge=0.0, lt=TOOL_RESEARCH_DEADLINE_LIFTED_CEILING_S, allow_inf_nan=False)]
)
CHAT_IMAGE_TYPES: tuple[str, ...] = ("png", "jpeg", "webp", "gif")
# Symbolic depth resolved per deployment, so a client never hard-codes an effort.
ReasoningDepth = Literal["quick", "standard", "thorough"]
# Prompt-count sources, see Settings.llm_token_count_source.
TokenCountSource = Literal["tokenize", "completion_usage", "auto", "estimate"]
TOKEN_COUNT_SOURCES: tuple[TokenCountSource, ...] = get_args(TokenCountSource)
# Dense quantization a new data generation is created with (docs/ingest.md section 8).
DenseQuantization = Literal["scalar_int8", "turboquant_bits4"]


_CGROUP_ROOT = Path("/sys/fs/cgroup")
_PROC_CGROUP = Path("/proc/self/cgroup")


def _quota_v2(cpu_max: Path) -> float | None:
    """`cpu.max` is "<quota> <period>"; quota "max" means none."""
    try:
        quota, period = cpu_max.read_text().split()
        if quota == "max":
            return None
        quota_us, period_us = int(quota), int(period)
    except (OSError, ValueError):
        return None
    return quota_us / period_us if quota_us > 0 and period_us > 0 else None


def _cgroup_cpu_quota(root: Path, proc_cgroup: Path) -> float | None:
    """CPUs granted by the tightest cgroup quota (v2 cpu.max from the own cgroup up to the
    root, since a parent's quota binds; else v1 cfs), or None."""
    own = "/"
    with contextlib.suppress(OSError):
        own = next(
            (l[3:] for l in proc_cgroup.read_text().splitlines() if l.startswith("0::")), "/"
        )
    node = root / own.strip("/")
    quotas = []
    for directory in (node, *node.parents):
        quota = _quota_v2(directory / "cpu.max")
        if quota is not None:
            quotas.append(quota)
        if directory == root:
            break
    if quotas:
        return min(quotas)
    try:
        quota_us = int((root / "cpu" / "cpu.cfs_quota_us").read_text())
        period_us = int((root / "cpu" / "cpu.cfs_period_us").read_text())
    except (OSError, ValueError):
        return None
    return quota_us / period_us if quota_us > 0 and period_us > 0 else None


def available_cpus(cgroup_root: Path | None = None, proc_cgroup: Path | None = None) -> int:
    """CPUs usable: min of affinity mask and cgroup quota, rounded down, at least 1."""
    cpus = os.process_cpu_count() or 2
    quota = _cgroup_cpu_quota(
        _CGROUP_ROOT if cgroup_root is None else cgroup_root,
        _PROC_CGROUP if proc_cgroup is None else proc_cgroup,
    )
    if quota is not None:
        cpus = min(cpus, int(quota))
    return max(1, cpus)


# "Group name=entry" pairs. A name holds no comma, equals sign, quote, "$" or backtick; an entry is a
# data key of the department Secret, so it can be no path.
_GROUP_NAME = r"[^ ,=\"'`$\x00-\x1f\x7f](?:[^,=\"'`$\x00-\x1f\x7f]{0,78}[^ ,=\"'`$\x00-\x1f\x7f])?"
_GROUP_ENTRY = _GROUP_NAME + r"=[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?"
DEPARTMENT_KEY_GROUPS_PATTERN = rf"^(?:|(?:{_GROUP_ENTRY})(?:,(?:{_GROUP_ENTRY})){{0,11}})$"


def bearer_auth_headers(api_key: str | None) -> dict[str, str]:
    """Outbound model headers: Bearer key (stripped; none when blank) plus W3C trace
    context from the active span, injected fail-open. Values must never reach logs."""
    headers: dict[str, str] = {}
    if api_key and api_key.strip():
        headers["Authorization"] = f"Bearer {api_key.strip()}"
    with contextlib.suppress(Exception):
        propagate.inject(headers)
    return headers


def new_http_client(timeout: float, connect_retries: int) -> httpx2.Client:
    """Outbound model client; transport retries are connect-only, so a POST is never re-sent."""
    return httpx2.Client(
        timeout=timeout,
        transport=httpx2.HTTPTransport(retries=connect_retries),
    )



# The names the read-whole stage takes (docs/agent.md#read-whole), restated by
# scripts/airgap/tunables.py. A document id is letters and digits joined by single - _ or .
# (a text document's or converted library's file stem); a member is a PDS member name. A
# library is named by its document id; a companion is a text document's id or LIBRARY(MEMBER).
READ_WHOLE_DOC_ID = r"[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*"
# Characters of one document id in the name keys, checked per name: the chart's pattern
# engine refuses nested repeats whose maximum counts multiply past 1000 (128 x 64 would).
READ_WHOLE_DOC_ID_MAX_CHARS = 128
READ_WHOLE_MEMBER = r"[A-Z@#$][A-Z0-9@#$]{0,7}"
READ_WHOLE_MAX_LIBRARIES = 64
READ_WHOLE_MAX_COMPANIONS = 16


def read_whole_names_pattern(name: str, most: int) -> str:
    """One to `most` comma-separated names, each matching `name`."""
    return f"(?:{name})(?:,(?:{name})){{0,{most - 1}}}"


READ_WHOLE_NAME_RULES: dict[str, tuple[re.Pattern[str], int]] = {
    "read_whole_libraries": (
        re.compile(read_whole_names_pattern(READ_WHOLE_DOC_ID, READ_WHOLE_MAX_LIBRARIES)),
        READ_WHOLE_MAX_LIBRARIES),
    "read_whole_companions": (
        re.compile(read_whole_names_pattern(
            rf"{READ_WHOLE_DOC_ID}(?:\({READ_WHOLE_MEMBER}\))?", READ_WHOLE_MAX_COMPANIONS)),
        READ_WHOLE_MAX_COMPANIONS),
}


# A *_TOOL_GROUPS key: at most 8 exact group names, comma-separated, or none. A quoted or padded name
# would permit nobody without a word, so the agent does not start with one.
_GROUP_NAME = r"""[^\s,"'$](?:[^,"'$\t\r\n]{0,118}[^\s,"'$])?"""
TOOL_GROUPS_PATTERN = rf"^(?:|{_GROUP_NAME}(?:,{_GROUP_NAME}){{0,7}})$"


@functools.lru_cache(maxsize=4)
def _site_map_of(text: str) -> SiteMap:
    return load_site_map(text)


@functools.lru_cache(maxsize=4)
def _systems_of(text: str) -> ZosSystems:
    return load_zos_systems(text)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    # Qdrant
    qdrant_url: str = "http://localhost:6333"
    qdrant_api_key: str | None = None
    qdrant_collection: str = "mainframe_manuals"
    # Query vs ingest-upsert timeouts, whole seconds (qdrant-client types timeout as int).
    qdrant_timeout_s: int = 30
    qdrant_ingest_timeout_s: int = 120
    # Shard/replication/write-consistency for created collections; None = server default,
    # never reconstructed from pod count. Shards are fixed at creation (no resharding).
    qdrant_shard_number: int | None = Field(default=None, ge=1)
    qdrant_replication_factor: int | None = Field(default=None, ge=1)
    qdrant_write_consistency_factor: int | None = Field(default=None, ge=1)
    # Comma-separated direct peer REST URLs for the placement gate; a load-balanced
    # QDRANT_URL cannot certify peer identity. None = unconfigured.
    qdrant_peer_urls: str | None = None

    # Embeddings: "vllm" (prod, OpenAI-compatible) or "hash" (CI/dev only).
    embed_mode: str = "vllm"
    embed_base_url: str | None = None
    embed_model: str | None = None
    # Dense-embed gateway key via secretKeyRef; unset keeps the keyless shape. Never logged.
    embed_api_key: str | None = None
    # Qwen3-Embedding-8B; a mismatch fails closed (gateway probe, Qdrant, manifest).
    dense_dim: int | None = 4096
    embed_timeout_s: float = 60.0
    # Per-POST embed bounds, separate from batch_size: at the site 128 chunks outlived the
    # gateway's 95 s cut while 16 took ~5 s. An oversize input goes alone, never truncated.
    embed_request_max_chars: int = Field(default=48_000, ge=1_000, le=1_000_000)
    embed_request_max_inputs: int = Field(default=16, ge=1, le=256)
    # Dense embed requests one call keeps in flight; 1 sends them one at a time. An ingest
    # worker's endpoint load is this many requests (docs/ingest.md "Request bound").
    embed_request_streams: int = Field(default=1, ge=1, le=16)
    # Operator-attested immutable model revision (the gateway shows only aliases); empty is
    # unattested and refused by vllm-mode ingest and serving. Never logged.
    embed_model_revision: str = ""

    @field_validator("embed_mode")
    @classmethod
    def _normalize_embed_mode(cls, v: str) -> str:
        return v.strip().lower()

    # Reasoning LLM (LiteLLM / vLLM)
    llm_base_url: str | None = None
    llm_model_reasoning: str | None = None
    # The model's id in the operator's models file: a label in logs and records.
    llm_model_id: str = Field(default="", pattern=r"^(?:[a-z0-9][a-z0-9-]{0,31})?$")
    # The served models after the first, as the deployment renders them from that file
    # (agent/served_models.py reads it); empty: the settings above are the only model's.
    llm_models: str = ""
    # What the answer levels low, medium and high mean: the models file's `levels` block as JSON
    # (rosetta/levels.py reads it); empty: its defaults.
    llm_levels: str = ""
    # The models a user may choose in the chat, each with its levels, as the deployment renders them from
    # the models file's `menu` block (agent/served_models.py reads it); empty: no request names both.
    llm_menu: str = ""
    # Reasoning gateway key; unset keeps the keyless shape. Never logged.
    llm_api_key: str | None = None
    # A user's reasoning-model calls carry the caller's own or a department's key instead of
    # llm_api_key, never both (agent/caller_key.py, docs/agent.md#caller-model-keys).
    caller_model_keys_enabled: bool = False
    # "Group name=entry" pairs, comma-separated: the Open WebUI groups that have a department key, and
    # which entry of the mounted Secret it is. A user in two of them gets the first one listed. The
    # pattern is the registry's (scripts/airgap/tunables.py).
    department_key_groups: str = Field(default="", pattern=DEPARTMENT_KEY_GROUPS_PATTERN)
    # The mounted Secret of department keys (one file per entry); set by the chart.
    department_keys_path: str = ""
    # Long because /v1/answer never retries.
    answer_timeout_s: float = 300.0
    # Excerpt caps fit one whole chunk (3500 + <=500 prefix), so a higher excerpt cap changes
    # nothing; context caps are the no-tokenizer fallback for 8 excerpts, their ceiling above
    # what the widest hit limits can pack.
    prompt_max_context_chars: int = Field(default=32000, ge=1000, le=2_000_000)
    prompt_max_context_chars_complex: int = Field(default=32000, ge=1000, le=2_000_000)
    prompt_max_chunk_chars: int = Field(default=4000, ge=500, le=10000)
    prompt_max_chunk_chars_complex: int = Field(default=4000, ge=300, le=5000)
    # query_max_chars refuses (422) longer /v1/search queries and product/version fields;
    # answer/chat search a longer message via a derived query. splunk_context truncates.
    query_max_chars: int = Field(default=2000, ge=200, le=20000)
    splunk_context_max_chars: int = Field(default=4000, ge=500, le=200_000)
    # For a model server that keeps the beginnings of prompts: "stable_cache" puts the static instruction
    # block first; "chat_first" keeps a chat's system message the same (docs/agent.md#chat-first).
    prompt_order: PromptOrder = Field(default="retrieval")
    # JCL/REXX/HLASM/C coding requests take the complex path and coding prompt extension.
    answer_coding_mode_enabled: bool = True
    # SPL requests take the complex path and SPL extension (wins over coding mode); off
    # pending prompt sign-off.
    answer_spl_mode_enabled: bool = False

    # Query-side prefix for asymmetric embedders; ingest chunks embed raw.
    dense_query_prefix: str = Field(
        default="Instruct: Given a web search query, retrieve relevant passages that answer the query\nQuery: "
    )
    # The operator's own task sentence in that prefix's form (docs/retrieval.md#tuning-keys); empty
    # keeps the prefix above. The form stays in code: it holds a line end and a closing blank, which
    # the operator file cannot carry. The pattern is the registry's (scripts/airgap/tunables.py).
    dense_query_instruction: str = Field(
        default="", pattern=r"^(?:|[A-Za-z0-9](?:[A-Za-z0-9 ,.-]{0,398}[A-Za-z0-9.])?)$",
    )

    # Hebrew prefix variants on the sparse query (retrieve/hebrew.py, docs/retrieval.md
    # section 7b): off by default; the list is the measured one, and hebrew.VARIANT_MAX_TERMS bounds
    # the added terms.
    query_hebrew_prefix_variants_enabled: bool = False
    query_hebrew_prefixes: str = Field(
        default=",".join(HEBREW_DEFAULT_PREFIXES),
        pattern=HEBREW_PREFIX_LIST_PATTERN,
    )
    # Hebrew comparison and complexity words (retrieve/split.py, agent/answer.py; docs/retrieval.md
    # section 3b, docs/agent.md#query-complexity) and Hebrew coding requests (agent/answer.py), read
    # with the prefix list above, and the English-decline line for a Hebrew question
    # (agent/answer.py): off by default.
    query_hebrew_markers_enabled: bool = False
    # Hebrew trap shapes in the injection screen (retrieve/screen.py, docs/retrieval.md section 5):
    # read from the settings each caller of the screen holds (every caller passes its request's).
    query_hebrew_trap_screen_enabled: bool = HEBREW_TRAPS_DEFAULT
    # Dotted data set names as a phrase on stored text (retrieve/name_phrase.py, docs/retrieval.md
    # section 7c), and the full-text index ingest builds for it (ingest/qdrant_io.py).
    retrieve_name_phrase_enabled: bool = False
    # The places an identifier question's own filter leaves free are filled from the relaxed filter,
    # and a numbered member (IEASYS00) also finds its documented form (IEASYSxx)
    # (retrieve/query.py async_search, docs/retrieval.md section 7e).
    retrieve_identifier_fill_enabled: bool = False
    # A search's word requests read the vector in which the first passage below a heading without
    # text carries that heading's words more strongly (retrieve/query.py word_reader,
    # docs/retrieval.md section 7f).
    retrieve_heading_entries_enabled: bool = False
    # A question whose vector cannot be had because the embedding endpoint is away is searched by
    # its words alone, and the answer says so (agent/word_fallback.py, docs/retrieval.md section 7g).
    word_search_fallback_enabled: bool = False
    # The phrase request's own time limit; on expiry the search is the ordinary one.
    retrieve_name_phrase_timeout_ms: int = Field(default=2000, ge=100, le=10000)
    ingest_text_phrase_index_enabled: bool = False
    # Where-used by exact name (retrieve/name_sweep.py, docs/retrieval.md section 7d): the
    # agent's POST /v1/where-used exists only while this is on; the ceilings bound one sweep, and its
    # page bound follows from the chunk ceiling (agent/where_used.py)
    # (the chunk ceiling also bounds the response: up to about 3.6 KB a chunk, 18 MB at 5000).
    name_sweep_enabled: bool = False
    name_sweep_max_chunks: int = Field(default=2000, ge=1, le=5000)
    name_sweep_timeout_s: float = Field(default=10.0, gt=0.0, le=120.0)

    # RRF fusion; k 60 measured 2026-10-21: r@1 0.658->0.702, r@5 0.930->0.956.
    rrf_k: int = Field(default=60, ge=1, le=100)
    # Dense search params, None = server default (docs/records/2026-10-22-search-params.md):
    # ef 128 pins the effective default; rescore x2 lifts overlap@8 0.984->1.000 for ~1 ms.
    dense_hnsw_ef: int | None = Field(default=128, ge=1, le=4096)
    dense_quant_rescore: bool | None = True
    dense_quant_oversampling: float | None = Field(default=2.0, ge=1.0, le=10.0)
    rrf_weight_dense_nl: float = Field(default=1.0, gt=0.0, le=10.0)
    rrf_weight_sparse_nl: float = Field(default=1.0, gt=0.0, le=10.0)
    rrf_weight_dense_identifier: float = Field(default=1.0, gt=0.0, le=10.0)
    rrf_weight_sparse_identifier: float = Field(default=3.0, gt=0.0, le=10.0)
    # BM25 multiplier per syntax/table chunk in rrf_fuse; 1.0 = none, changes need an eval.
    rrf_sparse_boost_syntax: float = Field(default=1.0, gt=0.0, le=10.0)
    rrf_sparse_boost_table: float = Field(default=1.0, gt=0.0, le=10.0)
    retrieve_max_chunks_per_page: int = Field(default=1, ge=1, le=10)
    # How a comparative question's two sides are merged (retrieve/query.py interleave_split_hits,
    # docs/retrieval.md section 3b): by_document, the sides take turns by document throughout;
    # by_evidence, only for the first few documents of each side, then by best evidence.
    retrieve_split_merge: SplitMerge = Field(default="by_document")
    # Points each dense and BM25 request reads per retrieval path while the reranker does not run
    # (with it, rerank_candidates); equals retrieve/query.py PREFETCH_LIMIT. At least 24, the
    # non-rerank fuse's own floor, so two legs always offer the fuse that many.
    retrieve_prefetch_limit: int = Field(default=40, ge=24, le=100)
    # Chunks kept per manual in every retrieval.
    retrieve_max_chunks_per_doc: int = Field(default=5, ge=1, le=100)
    # Hits per answer retrieval (/v1/search keeps its limit). The ceiling is about what one retrieval
    # returns at the default depths: 80 without rerank (40 dense, 40 sparse), rounded up; a deeper
    # rerank_candidates changes which hits these are, never how many.
    answer_hit_limit: int = Field(default=16, ge=1, le=100)
    # One lowest-effort call picks the answer's hits from a wider retrieval (docs/agent.md).
    answer_select_enabled: bool = True
    answer_select_candidates: int = Field(default=40, ge=2, le=100)
    # A question that names an identifier goes through selection too: a place in its list goes only to
    # a hit carrying the same named identifiers (docs/agent.md#candidate-selection). Never a trap.
    answer_select_identifiers_enabled: bool = False
    # The selection call names what the question needs and picks for each need; what it picks is
    # packed, filled only up to a small floor (docs/agent.md#selection-by-need).
    answer_select_by_need_enabled: bool = False
    # Seconds an ordinary turn's selection call may take before the turn packs the failure
    # order (reason "timeout"); 0 is no bound of the stage's own (answer_timeout_s and the
    # request deadline, as before). A research turn's call takes the smaller of this and its
    # stage budget (docs/agent.md#candidate-selection).
    answer_select_timeout_s: int = Field(default=0, ge=0, le=299)
    # Characters of each candidate's text the selection call reads. The ceiling covers a whole
    # chunk (ingest's EMBED_INPUT_MAX_BYTES, 8191); above the default a prompt past the served
    # window makes no call and the turn packs the failure order (reason "prompt_budget").
    answer_select_excerpt_chars: int = Field(default=600, ge=100, le=8192)
    # Append hits' reading-order neighbours within two pages: per-turn budget, per-hit cap.
    answer_expand_enabled: bool = True
    answer_expand_budget: int = Field(default=16, ge=0, le=128)
    answer_expand_per_hit: int = Field(default=4, ge=1, le=16)
    # Reading window (docs/agent.md#reading-window), inside neighbour expansion: a hit whose
    # document stores reading_position on every point gets the chunks within
    # answer_window_per_side positions either side instead of the page-limited walk, at most
    # answer_window_budget per turn; packing drops the farthest first when the prompt is full.
    answer_window_enabled: bool = False
    answer_window_per_side: int = Field(default=8, ge=1, le=32)
    answer_window_budget: int = Field(default=256, ge=0, le=1024)
    # Only the first answer_window_hits hits, in the order packing labels them, get a window; the
    # rest keep the walk. At or above the number of hits, every hit; 100 is answer_hit_limit's ceiling.
    answer_window_hits: int = Field(default=8, ge=1, le=100)
    # Near passages (docs/agent.md#near-passages): of the passages within 8 reading positions of a
    # hit, those whose stored vector is nearest the question's join the prompt, best first, until
    # this many tokens are used. 0: off, no read. Needs stored reading_position.
    answer_near_tokens: int = Field(default=0, ge=0, le=32000)
    # Document front (docs/agent.md#document-front): a question naming exactly one stored document
    # and nothing inside it gets that document's first this-many chunks in reading order beside
    # its hits, in the prompt room those leave. 0: off, no read. Needs stored reading_position.
    answer_document_front_chunks: int = Field(default=0, ge=0, le=128)
    # A chat answer citing a document with a stored header ends with one code-written currency
    # line per such document: its version, owner and status (docs/agent.md#the-currency-line).
    # Off: no header field is read and nothing changes.
    answer_currency_line_enabled: bool = False
    # An exact identifier of the question that a lookup over the whole index proves absent is named
    # to the model as not to be explained, and to the reader (docs/agent.md#not-filed). Off: no
    # lookup is made and nothing changes.
    answer_not_filed_enabled: bool = False
    # A coding answer's JCL, REXX, HLASM and C blocks are checked for their form by fixed rules, and
    # the answer ends with what was found (docs/agent.md#script-check).
    answer_script_check_enabled: bool = False
    # A request to write a script is searched by its text alone, a name in it filters nothing, and its
    # first excerpts are the site's guidance, an approved script and a whole manual example
    # (agent/script_places.py, docs/agent.md#script-places).
    answer_script_places_enabled: bool = False
    # An answer prompt holding a live observation states the excerpts and the observations
    # together as its evidence (docs/agent.md#live-evidence). Off: it states the excerpts alone.
    answer_observation_evidence_enabled: bool = True
    # The end of the answer prompt asks for the excerpt's number after each statement, shown as
    # [#n] (docs/agent.md#excerpt-numbers). Off: every prompt is unchanged, and a chat answer
    # only keeps a number the model wrote anyway from linking to another source.
    answer_excerpt_numbers_enabled: bool = False
    # One exact lookup per distinct identifier of a long pasted message, after the ordinary
    # retrieval (docs/agent.md#long-messages): at most _max lookups, _concurrency at a time,
    # within _budget_s; appended hits under the _packed_excerpts cap. Off: no lookup, no line.
    identifier_lookups_enabled: bool = False
    identifier_lookups_max: int = Field(default=24, ge=1, le=64)
    identifier_lookups_concurrency: int = Field(default=4, ge=1, le=16)
    identifier_lookups_budget_s: float = Field(default=10.0, gt=0.0, le=60.0, allow_inf_nan=False)
    identifier_lookups_packed_excerpts: int = Field(default=32, ge=1, le=64)
    # Read whole (docs/agent.md#read-whole): after expansion, each text document or library
    # member a hit is from is packed whole, by document rank, while _token_budget lasts; at
    # most _max_documents of them, each of at most _max_chunks chunks fetched _page_size at a
    # time, the stage within _budget_s. _libraries names the converted libraries (doc ids);
    # _companions names what is read with any member read whole. Off: no read, no line.
    read_whole_enabled: bool = False
    read_whole_token_budget: int = Field(default=65536, ge=1024, le=786432)
    read_whole_max_documents: int = Field(default=4, ge=1, le=16)
    read_whole_max_chunks: int = Field(default=256, ge=1, le=1024)
    read_whole_page_size: int = Field(default=64, ge=8, le=256)
    read_whole_budget_s: float = Field(default=10.0, gt=0.0, le=60.0, allow_inf_nan=False)
    read_whole_libraries: str = ""
    read_whole_companions: str = ""
    # Bounded follow-up search loop (ADR-0013); off refuses the field with 422. Enabling
    # needs request_deadline_s > stage budget + one search overrun.
    research_mode_enabled: bool = False
    # A round makes at most one search, so the search ceiling is the round ceiling plus one.
    research_max_rounds: int = Field(default=2, ge=1, le=6)
    research_max_searches: int = Field(default=3, ge=1, le=7)
    research_stage_budget_s: float = Field(default=30.0, gt=0.0, le=900.0, allow_inf_nan=False)
    research_max_packed_excerpts: int = Field(default=24, ge=1, le=256)
    research_plan_max_excerpts: int = Field(default=16, ge=1, le=64)
    # 4000 shows a whole chunk (3500 + <=500 prefix).
    research_plan_excerpt_chars: int = Field(default=2000, ge=100, le=4000)
    research_plan_max_tokens: int = Field(default=8192, ge=32, le=32768)
    # A research turn keeps candidate selection (when answer_select_enabled is on) instead of
    # bypassing it; the selection call then spends research_stage_budget_s (ADR-0013 D1, as
    # amended). Off: research turns bypass selection as before.
    research_select_enabled: bool = False
    # Chat streams that are not tool research (ADR-0017 D6): closed-vocabulary progress frames
    # as each step starts and ends; off, such a stream carries none. Every chat stream has the
    # keepalive comments whatever this says, and a tool-research stream states its steps by its
    # own mode switch.
    chat_stream_progress_enabled: bool = False
    # State of play (docs/agent.md#state-of-play): one model call over the chat the request
    # carries; off refuses the field with 422. The cap is the draft's output tokens beyond the
    # thinking reserve. The strip key lets a chat that read from z/OS be summarised with each
    # reading's answer replaced by a name-and-time line (ADR-0012, amended 2026-12-10).
    state_of_play_enabled: bool = False
    state_of_play_max_tokens: int = Field(default=900, ge=32, le=16384)
    state_of_play_zos_strip_enabled: bool = False
    # Bounded model-directed read stage (ADR-0017); off refuses the field with 422. A tool
    # runs only when the operator lists it here (comma-separated; closed set, see
    # TOOL_RESEARCH_TOOL_NAMES) and, for a z/OS tool, the bridge registers it. The limits can
    # only lower the ceilings in agent/answer_tools.py, and their ranges are those ceilings.
    tool_research_enabled: bool = False
    tool_research_tools: str = ""
    # The tools this model may use of those the site allows; empty: all of them, "none": none.
    # Set in the models file only.
    llm_tools: str = Field(default="", pattern=MODEL_TOOLS_PATTERN)
    # The modes it answers in, of those the site has on; empty: all of them, "none": none. The same.
    llm_modes: str = Field(default="", pattern=r"^(?:|none|(?:research|coding)(?:,(?:research|coding))*)$")
    # The secret the docs Pipe sends while the mode is on (ADR-0017 D4): a live read needs it
    # (32+ of A-Za-z0-9_-) plus an audit tag, whether or not z/OS reads are on. Never logged.
    tool_research_entry_secret: str | None = None
    # The Open WebUI groups whose members may use each live source (agent/tool_groups.py), comma
    # separated exact names. Empty: nobody.
    zos_tool_groups: str = Field(default="", pattern=TOOL_GROUPS_PATTERN)
    splunk_tool_groups: str = Field(default="", pattern=TOOL_GROUPS_PATTERN)
    gitlab_tool_groups: str = Field(default="", pattern=TOOL_GROUPS_PATTERN)
    # The key the docs Pipe signs a user's Open WebUI groups with (agent/user_groups.py), and the one
    # it replaces during a rotation. Unset: no request has groups. Never logged.
    group_statement_key: str | None = None
    previous_group_statement_key: str | None = None
    tool_research_max_steps: int = Field(default=6, ge=1, le=30)
    tool_research_max_zos_calls: int = Field(default=2, ge=1, le=20)
    # Reads of every source of one answer together, step 0 included, beside each source's own ceiling.
    tool_research_max_source_calls: int = Field(default=12, ge=1, le=30)
    # Rows one member_list (newest first) or dataset_list (by name) observation keeps; the planning prompt's head of
    # an observation (answer_tools.PLAN_OBSERVATION_CHARS) bounds it too, whichever is smaller.
    tool_research_listing_rows: int = Field(default=50, ge=1, le=100)
    # Model-written manuals searches per answer, apart from the first retrieval.
    tool_research_max_searches: int = Field(default=2, ge=1, le=4)
    # With a source tool in the catalogue, a turn the manuals cannot seed still gets an
    # investigation and an answer from what it read (ADR-0017 D1 as proposed 2026-12-16; the
    # rule is answer_tools.run_tool_research's). Needs answer_observation_evidence_enabled, the
    # only wording that lets an answer rest on an observation alone, and is off with it unless set.
    tool_research_without_excerpts_enabled: bool = True
    # The codes beside a failure that only a live read showed are looked up in the manuals after the reads
    # (agent/codes_read.py), with the limits of the identifier lookups. Off: every turn unchanged.
    tool_research_code_lookups_enabled: bool = False
    tool_research_stage_budget_s: float = Field(default=20.0, gt=0.0, le=900.0, allow_inf_nan=False)
    # Time kept for the one answer call after the stage: start-up counts it, and at run
    # time no wait of the stage runs into it (answer_tools.time_before_reserve).
    tool_research_answer_reserve_s: float = Field(
        default=232.0, ge=0.0, le=3600.0, allow_inf_nan=False
    )
    tool_research_plan_max_tokens: int = Field(default=8192, ge=32, le=32768)
    # The effort of every tool-research planning call (the first attempt and its length retry),
    # and the effort its prompt-fit count and retry cap are taken at: lowest, the lowest offered,
    # as the quick depth resolves it; any other must be listed in LLM_REASONING_EFFORTS and sent
    # (LLM_EFFORT_TRANSPORT not none). The answer call, research mode's planning and every other
    # auxiliary call keep their own efforts.
    tool_research_plan_effort: PlanEffort = Field(default="lowest")
    # Earlier reads (ADR-0017 D1, proposed amendment of 2026-12-16): each planning prompt of a
    # follow-up lists the reads earlier answers of the chat state, names and outcomes only
    # (agent/earlier_reads.py). The most listed can only lower earlier_reads.MAX_EARLIER_READS.
    tool_research_earlier_reads_enabled: bool = False
    tool_research_earlier_reads_max: int = Field(default=12, ge=1, le=24)
    # Several reads per planning step (ADR-0017, proposed amendment of 2026-12-17): above 1 one
    # planning reply may name up to this many reads, of any listed tools, and the loop runs them
    # at the same time; at 1 every prompt, request and response is as before. The in-flight keys
    # hold, per source and for the whole agent process, how many further reads of the loop's
    # steps (every read of a step after its first, which takes no slot) run at once
    # (answer_tools.InFlight); they bind only above 1. Step 0 and the ordinary read are outside
    # them. A further z/OS read keeps its slot until its bridge request has ended in its worker
    # thread, whatever ended the step's wait (answer_tools.to_its_end). Splunk and GitLab are 1:
    # their gateways hold the agent's calls of every pod to 3 and 4 in flight and let a call
    # over that wait for a short time (ADR-0017 S15), so a pod queues few of them there.
    tool_research_reads_per_step: int = Field(default=1, ge=1, le=8)
    tool_research_zos_in_flight: int = Field(default=2, ge=1, le=8)
    tool_research_splunk_in_flight: int = Field(default=1, ge=1, le=8)
    tool_research_gitlab_in_flight: int = Field(default=1, ge=1, le=8)
    tool_research_searches_in_flight: int = Field(default=2, ge=1, le=8)
    # A step that made no call (every read it named refused, or a reply that is no action) is
    # stated to the next planning call and the loop plans once more instead of ending: once in a
    # row, inside every bound (ADR-0017, amendment of 2026-12-19; the rule is
    # answer_tools.run_tool_research's). Off: every prompt and every stop as before.
    tool_research_replan_enabled: bool = False
    # The planner is shown the site's own z/OS names that fit the question and, for a request that
    # brought nothing, what was wrong and the close names; a request refused before anything was
    # sent takes no place under its source's ceiling, a few times a turn (ADR-0017,
    # amendment of 2026-12-23; agent/tool_guidance.py). Off: every prompt, stop and answer as before.
    tool_research_guidance_enabled: bool = False
    # The bridge's two lists, as the chart gives them to the agent while guidance is on: whole
    # libraries, then exact names, comma-separated. Never logged; the bridge decides each read.
    tool_research_listed_libraries: str = ""
    tool_research_listed_datasets: str = ""
    # The site map (rosetta/site_map.py) as one line of JSON, from the site's own file
    # (SITE_MAP_FILE): systems and their symbols, library kinds in search order, facts. Used only
    # while guidance is on, for turns that may use z/OS. Empty: nothing of it applies. Never logged.
    tool_research_site_map: str = ""
    # One dataset_read of a question may ask for the member together with the members it uses:
    # code follows the names in the text, at most 12 members and 4 levels, one read at a time, each
    # with every check of an ordinary read (agent/follow.py; ADR-0017, amendment accepted
    # 2026-12-24). Off: every prompt, request and answer as before.
    tool_research_follow_enabled: bool = False
    # The planner sees the relevant part of a long read instead of its first characters and the newest
    # excerpts first, and keeps short notes, each on a line it was shown, that code copies; the answer
    # shares its room for reads fairly (ADR-0017, amendment accepted 2026-12-24;
    # agent/plan_memory.py, agent/read_parts.py). Off: every prompt, request and answer as before.
    tool_research_notes_enabled: bool = False
    # Reads of one round of an investigation, which a message that starts with "investigate" asks for;
    # 0: there is none, and every prompt, request and answer is as before (ADR-0017, amendment
    # accepted 2026-12-24; agent/investigate.py).
    investigation_reads: int = Field(default=0, ge=0, le=30)
    # The Splunk tool (ADR-0017 D3, D4): the agent is the one caller of the Splunk gateway, at
    # this URL with its own secret (32+ of A-Za-z0-9_-), and waits for one
    # search at most this long. Both are required while splunk_search is listed; never logged.
    tool_research_splunk_url: str | None = None
    tool_research_splunk_secret: str | None = None
    tool_research_max_splunk_calls: int = Field(default=2, ge=1, le=8)
    # The operator's own templates offered to the planner (ADR-0017 S13). The Splunk gateway reads the
    # same variable and refuses to start with more marked; the agent offers the first this many.
    tool_research_max_splunk_templates: int = Field(default=12, ge=1, le=200)
    tool_research_splunk_timeout_s: float = Field(default=60.0, ge=5.0, le=120.0, allow_inf_nan=False)
    # ADR-0017 D6: "no Splunk tool is offered before that check" (the paced slow-model check: a
    # paced stream with keepalives outlives the site router's idle limit, recorded with the
    # qualification receipt, D8). The record names no machine-readable receipt, so the operator
    # acknowledges the check here. The record lifts D6's interim bound on tool_research_deadline_s
    # (below 3600 s here; validate, deploy and the chart hold it below the route timeout), and
    # splunk_search also needs an operation deadline above 300 s (decided 2026-12-10).
    tool_research_splunk_paced_check: bool = False
    # The GitLab tools (ADR-0017 D3, D4): the agent is the one caller of the GitLab gateway, at
    # this URL with its own secret (32+ of A-Za-z0-9_-), and waits for one read
    # at most this long. Required while one of them is listed.
    tool_research_gitlab_url: str | None = None
    tool_research_gitlab_secret: str | None = None
    tool_research_max_gitlab_calls: int = Field(default=2, ge=1, le=12)
    tool_research_gitlab_timeout_s: float = Field(default=30.0, ge=5.0, le=120.0, allow_inf_nan=False)
    # The runner of the tools that the site made itself (ADR-0036), such as http://rag-site-tools:8090: a chat answer's
    # tool research may call them. Unset: there are none.
    site_tools_url: str | None = None
    # The Open WebUI groups whose members may use them. Empty: whoever may use every source that a tool reads. It only narrows that.
    site_tool_groups: str = Field(default="", pattern=TOOL_GROUPS_PATTERN)
    # The Open WebUI groups whose members may try a tool that is not live yet, with an API key of their own (agent/site_drafts.py).
    # Empty: nobody, and the route is not there.
    site_tool_author_groups: str = Field(default="", pattern=TOOL_GROUPS_PATTERN)
    # Operation deadline of a mode request, from handler entry (ADR-0017 D6): it replaces
    # request_deadline_s for that request once the mode is known; 0 keeps request_deadline_s.
    # With the paced check recorded the lifted bound holds instead (_tool_research_deadline_ceiling).
    tool_research_deadline_s: float = Field(
        default=0.0, ge=0.0, lt=TOOL_RESEARCH_DEADLINE_CEILING_S, allow_inf_nan=False
    )

    # Effort per path, forwarded verbatim; the chart and air-gap mirror carry the same value
    # (test-pinned).
    llm_reasoning_effort_simple: ReasoningEffort = Field(default="medium")
    llm_reasoning_effort_complex: ReasoningEffort = Field(default="medium")
    # Efforts the served template accepts (stock Qwen3.8: low,medium,xhigh).
    llm_reasoning_efforts: str = Field(default="low,medium,xhigh")
    # The effort of the quick and the thorough answer depth; the lowest and the highest one listed
    # above unless named. Set in the models file only. The auxiliary calls take the lowest listed.
    llm_reasoning_effort_quick: PlanEffort = Field(default="lowest")
    llm_reasoning_effort_thorough: ThoroughEffort = Field(default="highest")
    llm_temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    # Extra chat-body JSON and effort transport, validated at startup (model_args;
    # docs/agent.md, model request arguments).
    llm_extra_body: str = Field(default="")
    llm_effort_transport: EffortTransport = Field(default="top_level")

    # budget = max_model_len - output and thinking reserves - fixed prompt - margin; must not
    # exceed the served window. With a verified count the reserves also
    # go out as max_tokens. Visible answers reached 2331 tokens.
    llm_max_model_len: int = Field(default=262144, ge=512, le=1_048_576)
    llm_reserved_output_tokens: int = Field(default=2560, ge=128, le=65536)
    # Thinking shares the completion window; 8192 is provisional until xhigh is measured.
    llm_thinking_reserve_tokens_simple: int = Field(default=8192, ge=0, le=65536)
    # Unpriced thinking truncated 0.81 of complex rows at a 4096 window.
    llm_thinking_reserve_tokens_complex: int = Field(default=8192, ge=0, le=65536)
    # Raises the final answer call's max_tokens (0: unset, the cap is the two reserves). Set, the
    # cap rises to the window room the counted prompt leaves, never below the reserves' sum; an
    # image turn keeps that sum, and a large prompt whose count could not be verified is still
    # sent with no cap, as before (docs/agent.md#answer-output-ceiling).
    # The top is the largest max_tokens the two reserves can already send.
    llm_answer_output_ceiling: int = Field(default=0, ge=0, le=131_072)
    # One more call for a final answer cut by the length limit before any of it was shown, at
    # the lowest offered effort (none when that effort was used or efforts are not sent), and
    # for a planning reply cut by it, at twice its cap (docs/agent.md#length-recovery). Off: no
    # call is repeated.
    llm_length_retry_enabled: bool = False
    llm_token_safety_margin: int = Field(default=128, ge=0, le=1024)
    # Complex-path narrative cap above the largest chunk (~1150 tokens); a higher cap changes
    # nothing.
    llm_max_chunk_tokens_narrative: int = Field(default=1200, ge=50, le=2048)
    llm_tokenize_timeout_s: float = Field(default=5.0, gt=0.0, le=60.0)
    # Prompt-count source (docs/agent.md#token-count-sources); each count is bounded by
    # LLM_TOKENIZE_TIMEOUT_S.
    llm_token_count_source: TokenCountSource = Field(default="auto")
    # Large prompts (docs/agent.md#large-prompt-budget): a completion never counts a large prompt
    # its byte bound proves to fit, and an uncounted answer prompt is sent with the cap that bound
    # allows when it is at least half the full cap.
    llm_large_prompt_budget_enabled: bool = False
    llm_stream: bool = Field(default=False, description="Stream chat completions to measure TTFT")

    # Multi-turn chat engine
    # Search an identifier-free follow-up also as the previous user message.
    chat_followup_anchor_enabled: bool = True
    # With it, the anchor is the latest earlier message that has a subject (agent/chat_topic.py,
    # docs/agent.md#follow-up-topic); off, always the previous one.
    chat_followup_topic_enabled: bool = False
    # Abuse-only body cap; the Pipe valve MAX_BODY_CHARS must carry the same value.
    chat_max_body_chars: int = Field(default=131072, ge=1000, le=1048576)
    chat_max_turns: int = Field(default=10, ge=1, le=200)
    # Characters kept of each prior chat message while the prompt fits the window
    # (docs/agent.md#earlier-messages); chat_max_body_chars refuses a longer request first.
    chat_max_prior_turn_chars: int = Field(default=60_000, ge=200, le=200_000)
    # Chat auto-compact (docs/agent.md#chat-auto-compact): the chat is sent whole until an answer's
    # prompt reaches this many tokens, then its older part becomes a summary. 0 = off. It replaces
    # the two caps above and raises the chat's body limit (chat_body_limit).
    chat_compact_at_tokens: int = Field(default=0, ge=0, le=1_000_000)
    _chats_of_tokens: int = PrivateAttr(default=0)
    # Pasted chat images (docs/agent.md#chat-images); off until --probe-image passes.
    chat_images_enabled: bool = False
    # Decoded bytes, images per request, pixels per image (5 MiB, 3, 2048 px squared).
    chat_image_max_bytes: int = Field(default=5242880, ge=1024, le=20971520)
    chat_image_max_count: int = Field(default=3, ge=1, le=8)
    chat_image_max_pixels: int = Field(default=4194304, ge=4096, le=33554432)
    # Accepted types; GIF is off by default (only its first frame is meaningful).
    chat_image_types: str = Field(default="png,jpeg,webp")
    # Image-read call: completion cap, kept chars, timeout (also <= half the deadline
    # left). One attempt, at the lowest offered effort.
    chat_image_read_max_tokens: int = Field(default=4096, ge=256, le=32768)
    chat_image_read_max_chars: int = Field(default=4000, ge=500, le=20000)
    chat_image_read_timeout_s: float = Field(default=60.0, gt=0, le=600)
    # Tokens priced per image (counts are text-only); a site sets its probe measurement.
    llm_image_token_reserve: int = Field(default=6144, ge=256, le=65536)

    # Answer feedback (ADR-0005), best-effort off the answer path. No rater identity:
    # the agent port is reachable without the OAuth proxy.
    feedback_enabled: bool = False
    # Also keep answers that used a live source and turns that failed, marked, screened for
    # passwords and for at most 90 days (feedback/store.py).
    feedback_live_and_failed_enabled: bool = False
    # What a replay of a rated answer needs, kept with its record (agent/replay_part.py).
    feedback_replay_enabled: bool = False
    feedback_url: str | None = None
    feedback_api_key: str | None = None
    feedback_queue_size: int = Field(default=256, ge=1, le=10000)
    feedback_timeout_s: float = Field(default=2.0, gt=0.0, le=30.0)
    # Bounded shutdown drain of queued records; what is left is counted dropped.
    feedback_drain_timeout_s: float = Field(default=2.0, ge=0.0, le=30.0)
    # Feedback service only: SQLite path on its RWO PVC, bearer token (Secret), retention.
    feedback_store_path: str = "/data/feedback.sqlite3"
    feedback_service_token: str | None = None
    feedback_retention_days: int = Field(default=180, ge=1, le=3650)
    # Self-scheduled purge: first delay after start, then interval.
    feedback_purge_first_delay_s: float = Field(default=30.0, ge=0.0, le=3600.0)
    feedback_purge_interval_s: float = Field(default=86400.0, ge=60.0, le=604800.0)

    # Admission and total deadline (docs/agent.md section 6a); 0 = unlimited until site
    # measurements. Overflow is 503 overloaded, expiry 504 deadline_exceeded; probes exempt.
    request_max_concurrent: int = Field(default=0, ge=0, le=1000)
    # One model's share of those slots (models file); 0 = only the total counts.
    llm_max_concurrent: int = Field(default=0, ge=0, le=1000)
    request_queue_max: int = Field(default=0, ge=0, le=1000)
    request_queue_wait_s: float = Field(default=5.0, ge=0.0, le=300.0)
    request_deadline_s: float = Field(default=0.0, ge=0.0, le=3600.0)
    # Body cap refused before parse (413); per-replica body budget waits without reading
    # the socket up to request_queue_wait_s, then 503. Budget >= one capped body.
    request_max_body_bytes: int = Field(default=25165824, ge=1048576, le=268435456)
    request_body_budget_bytes: int = Field(default=134217728, ge=1048576, le=4294967296)
    # Embed-input char bound (0 = none): over-bound input is refused before embedding,
    # never truncated (query 422, ingest records a document error).
    embed_max_input_chars: int = Field(default=0, ge=0, le=1_000_000)

    # Per-document ingest bounds (0 = none); over-bound is DocumentTooLarge, never partial.
    ingest_max_pdf_bytes: int = Field(default=0, ge=0)
    ingest_max_doc_pages: int = Field(default=0, ge=0)
    ingest_max_doc_chunks: int = Field(default=0, ge=0)
    # Text documents the walk takes beside PDFs (docs/ingest.md section 1): Markdown (.md)
    # files, and plain-text (.txt) files. With both off the corpus is its PDFs.
    ingest_text_md_enabled: bool = True
    ingest_text_txt_enabled: bool = False
    # Per-text-document bounds, checked before the text reaches the chunker; over-bound is
    # DocumentTooLarge. A text line has no page to bound it, so the line bound keeps one
    # unbreakable line from becoming one oversized chunk.
    ingest_max_text_bytes: int = Field(default=8388608, ge=1024, le=67108864)
    ingest_max_text_line_chars: int = Field(default=16384, ge=256, le=1000000)
    # Two-step publication (docs/install_and_ops.md#upgrade-across-a-rules-change): the run
    # builds, seals and verifies the new generation, then stops before the alias switch with
    # the build still recorded; the identical rerun without it resumes that sealed build,
    # embeds nothing, verifies it again and switches.
    ingest_hold_before_switch: bool = False

    # Dir for parse workers' private PDF copies; the ingest Job uses /work scratch.
    ingest_parse_tmp_dir: str = ""

    # Connect-only retries (request never sent), so safe for any method; no request retries.
    http_connect_retries: int = Field(default=2, ge=0, le=5)
    http_max_connections: int = Field(default=200, ge=10, le=2000)
    http_max_keepalive_connections: int = Field(default=100, ge=5, le=1000)

    # A cold vLLM can take ~10 s to answer the embed ping. With WORD_SEARCH_FALLBACK_ENABLED a
    # question's own embed call waits no longer than the ping either.
    health_qdrant_timeout_s: float = 5.0
    health_embed_timeout_s: float = 10.0
    # The rerank probe is a real GPU call, so its outcome is cached for the TTL.
    health_rerank_timeout_s: float = Field(default=5.0, gt=0.0, le=60.0)
    health_rerank_ttl_s: float = Field(default=15.0, ge=0.0, le=300.0)

    # Alias-to-generation validation TTL; requests bind the validated physical name, so an
    # alias swap cannot redirect an in-flight request. 0 = validate every request.
    representation_cache_ttl_s: float = Field(default=5.0, ge=0.0, le=300.0)

    # Hash mode must be explicitly allowed; vllm settings are validated before listening.
    allow_hash_mode: bool = False
    log_level: str = "INFO"

    # OpenTelemetry (tracing.py); off until OTEL_EXPORTER_OTLP_ENDPOINT is set.
    otel_exporter_otlp_endpoint: str | None = None
    otel_sample_ratio: float = Field(default=1.0, ge=0.0, le=1.0)
    otel_export_queue_size: int = Field(default=2048, ge=64, le=65536)
    otel_export_timeout_ms: int = Field(default=5000, ge=100, le=60000)

    # Prometheus GET /metrics; opt-in.
    metrics_enabled: bool = False

    ingest_workers: int = Field(
        default_factory=lambda: max(1, available_cpus() - 1)
    )
    # batch_size bounds 16-256 are project policy (docs/ingest.md).
    batch_size: int = Field(default=128, ge=16, le=256)
    # Parallel Qdrant upsert streams.
    ingest_upsert_streams: int = Field(default=4, ge=1, le=8)
    # Scroll page size; throughput only, listings always paginate to exhaustion.
    ingest_scan_page_size: int = Field(default=1000, ge=100, le=10000)
    # Bulk copies size upserts by bytes: 1000 x 4096-dim points are ~52 MB of JSON, over
    # Qdrant's 32 MiB max_request_size_mb.
    ingest_copy_request_bytes: int = Field(
        default=24 * 1024 * 1024, ge=1024 * 1024, le=32 * 1024 * 1024
    )
    # Processes that read the pages of a content seal (docs/ingest.md#page-workers);
    # 1 reads them in the ingest process itself.
    ingest_seal_readers: int = Field(default=1, ge=1, le=16)
    # The schema a NEW content seal is written in (docs/ingest.md#seal-schema): 1 hashes each
    # vector as JSON text, 2 as framed 32-bit values. A check uses the stored seal's own schema.
    ingest_seal_schema: int = Field(default=1, ge=1, le=2)
    # Processes that copy the pages of the staging data copy (docs/ingest.md#page-workers);
    # 1 copies them in the ingest process itself.
    ingest_copy_streams: int = Field(default=1, ge=1, le=16)
    # A rerun finishes, in place, the staging data copy an interrupted run of the same build
    # left part way, so the build can still carry (docs/ingest.md#interrupted-copy); false
    # leaves that copy as it is and the carry guard re-embeds every document, as before.
    ingest_finish_interrupted_copy: bool = True
    # The staging copy moves each page as the server's own JSON bytes, never decoding a point
    # (docs/ingest.md#copy-passthrough); false copies through the client's point objects.
    ingest_copy_passthrough: bool = False
    # Point writes go to the client's REST remote, skipping the client's local-inference walk over
    # every vector value (docs/ingest.md#direct-writes); false writes with client.upsert.
    ingest_direct_writes: bool = False
    # The ingest process's own Qdrant clients ask for uncompressed answers, as the agent's does
    # (docs/ingest.md#uncompressed-reads); false keeps the client's default gzip.
    ingest_uncompressed_reads: bool = False
    # Carried documents whose markers one request writes and sweeps (docs/ingest.md#carry-batch);
    # 1 writes and sweeps them one document at a time.
    ingest_carry_batch: int = Field(default=1, ge=1, le=256)
    # Seconds the alias switch may wait for the staging data collection to report green
    # (docs/ingest.md#swap-index-wait); 0 switches without reading its status.
    ingest_swap_index_wait_s: int = Field(default=0, ge=0, le=172800)
    # The alias switch takes no snapshot of the index it leaves, and the run ends by deleting those
    # of every older published index, once each Qdrant peer names the new one
    # (docs/ingest.md#drop-old-snapshots); false takes one at each switch and deletes none.
    ingest_drop_old_snapshots: bool = False
    # The staging data copy is made by the Qdrant peers themselves: each recovers each staging
    # shard from one peer's stream of the live shard (docs/ingest.md#server-side-copy); false, or
    # a layout that copy was not proven on, copies through the points API.
    ingest_copy_server_side: bool = False
    # A staging generation's optimizers are off while a run writes points into it, and restored
    # before its gates, where the run waits until every peer has built its indexes
    # (docs/ingest.md#deferred-optimizers); false writes with the optimizers running, as before.
    ingest_defer_optimizers: bool = True
    # Dense quantization of a newly created data generation; a live generation is never
    # changed in place, and a steady run whose live form differs builds a carried one.
    dense_quantization: DenseQuantization = "scalar_int8"
    # What a forced build across an extraction-rules change does with live's stored dense
    # vectors (docs/ingest.md#dense-reuse, ADR-0023): fresh embeds every chunk; report embeds
    # every chunk too and logs what reuse would take; reuse takes the matching stored vectors.
    ingest_dense_reuse: Literal["fresh", "report", "reuse"] = "fresh"

    @model_validator(mode="after")
    def _body_budget_holds_one_body(self) -> Settings:
        if self.request_body_budget_bytes < self.request_max_body_bytes:
            raise ValueError("REQUEST_BODY_BUDGET_BYTES must be at least REQUEST_MAX_BODY_BYTES")
        return self

    @model_validator(mode="after")
    def _group_statement_key_is_its_own(self) -> Settings:
        """A secret with two uses would let one request pass as the other."""
        others = {(secret or "").strip() for secret in (self.zowe_mcp_pipe_secret, self.tool_research_entry_secret)}
        for key in (self.group_statement_key, self.previous_group_statement_key):
            if key and key.strip() in others - {""}:
                raise ValueError("GROUP_STATEMENT_KEY must not hold the value of another secret of the docs Pipe")
        return self

    @model_validator(mode="after")
    def _changed_limits_fit(self) -> Settings:
        """The rules of limits.yaml (limits.RULES) this process can judge, as the deploy did."""
        def value(name: str) -> limits.Number:
            entry = limits.BY_NAME.get(name)
            setting = (entry.env["agent"] if entry else name).lower()
            if entry and setting not in type(self).model_fields:  # a constant of the code
                return limits.amount(limits.read(name, "agent", os.environ))
            held: limits.Number = getattr(self, setting)
            return held

        for name, said in limits.broken(value, pod="agent"):
            raise ValueError(f"{name} ({limits.FILE}): {said}")
        return self

    @model_validator(mode="after")
    def _chat_compact_fits_the_window(self) -> Settings:
        """The threshold counts the whole prompt, excerpts and observations included, so only the
        output reserve, the larger thinking reserve and the margin stand beside it. Restated by
        scripts/airgap/model_config.py (require_chat_compact_fits)."""
        if not self.chat_compact_at_tokens:
            return self
        if self.chat_compact_at_tokens < CHAT_COMPACT_MIN_TOKENS:
            raise ValueError(f"CHAT_COMPACT_AT_TOKENS must be 0 or at least {CHAT_COMPACT_MIN_TOKENS}")
        beside = (
            self.llm_reserved_output_tokens + self.llm_token_safety_margin
            + max(self.llm_thinking_reserve_tokens_simple, self.llm_thinking_reserve_tokens_complex)
        )
        if self.chat_compact_at_tokens + beside > self.llm_max_model_len:
            raise ValueError(
                "CHAT_COMPACT_AT_TOKENS plus LLM_RESERVED_OUTPUT_TOKENS, the larger thinking reserve "
                "and the token safety margin must not exceed LLM_MAX_MODEL_LEN"
            )
        return self

    @model_validator(mode="after")
    def _task_window_fits_the_model(self) -> Settings:
        """Restated by scripts/airgap/model_config.py (require_task_window_fits), which also judges LLM_GOAL_COMPACT_AT_TOKENS, as the worker does."""
        if self.llm_goal_window_tokens and not 65_536 <= self.llm_goal_window_tokens <= self.llm_max_model_len:
            raise ValueError(f"LLM_GOAL_WINDOW_TOKENS must be 0 or from 65536 to {self.llm_max_model_len}, which is LLM_MAX_MODEL_LEN")
        return self

    def chat_body_limit(self) -> int:
        """The most characters one chat request may hold: the request-size guard, or with
        auto-compact on the characters a chat of that many tokens can have. Of several served
        models with auto-compact each takes the largest one's chats (`take_chats_of`)."""
        if not self.chat_compact_at_tokens:
            return self.chat_max_body_chars
        tokens = max(self.chat_compact_at_tokens, self._chats_of_tokens)
        return max(self.chat_max_body_chars, CHAT_COMPACT_CHARS_PER_TOKEN * tokens)

    def take_chats_of(self, tokens: int) -> None:
        """The largest auto-compact threshold served beside this model: a chat that grew with that
        one is then taken whole, and what this model cannot hold is summarised, not refused."""
        self._chats_of_tokens = tokens

    def chat_history_messages(self) -> int:
        """How many earlier messages of a chat a turn uses; with auto-compact on, all of them."""
        return sys.maxsize if self.chat_compact_at_tokens else self.chat_max_turns

    @model_validator(mode="after")
    def _callers_keys_reach_the_gateway_encrypted(self) -> Settings:
        """Checked for every served model, each being its own Settings."""
        if self.caller_model_keys_enabled and self.llm_base_url and not self.llm_base_url.startswith("https://"):
            raise ValueError(
                "CALLER_MODEL_KEYS_ENABLED=true needs an https:// LLM_BASE_URL (or GATEWAY_BASE_URL): the model "
                "keys of users and departments would cross the network unencrypted. Set the gateway's https:// "
                "address, with GATEWAY_CA_CONFIGMAP for a site CA, or CALLER_MODEL_KEYS_ENABLED=false")
        return self

    @model_validator(mode="after")
    def _feedback_endpoint_when_enabled(self) -> Settings:
        if self.feedback_enabled and not (
            self.feedback_url and self.feedback_api_key and self.feedback_api_key.strip()
        ):
            raise ValueError("FEEDBACK_ENABLED requires FEEDBACK_URL and FEEDBACK_API_KEY")
        if self.feedback_live_and_failed_enabled and not self.feedback_enabled:
            raise ValueError("FEEDBACK_LIVE_AND_FAILED_ENABLED=true needs FEEDBACK_ENABLED=true")
        if self.feedback_replay_enabled and not self.feedback_enabled:
            raise ValueError("FEEDBACK_REPLAY_ENABLED=true needs FEEDBACK_ENABLED=true")
        return self

    def rerank_limit_s(self) -> float | None:
        """Seconds the scoring of one search may take in all while the agent answers from the fused
        order past it (docs/retrieval.md section 6): a quarter of the request deadline, None
        without a deadline."""
        return self.request_deadline_s / 4 if self.request_deadline_s > 0 else None

    def research_search_overrun_s(self) -> float:
        """Timeouts of one in-flight search the research start-up rule counts: embed + Qdrant, and
        with rerank on rerank_timeout_s for each of the search's rerank requests
        (ceil(rerank_candidates / rerank_batch_size)) but one, at least one, also when
        rerank_concurrency sends several at once. The one request not
        counted is the rule's shortfall as it stood at the defaults (2 requests, 1 timeout counted);
        every request the rerank keys add is counted."""
        overrun = float(self.embed_timeout_s) + float(self.qdrant_timeout_s)
        if self.rerank_enabled:
            requests = math.ceil(self.rerank_candidates / self.rerank_batch_size)
            overrun += float(self.rerank_timeout_s) * max(1, requests - 1)
        return overrun

    @model_validator(mode="after")
    def _dense_query_instruction_is_the_prefix(self) -> Settings:
        """One owner of the text every dense query carries: `dense_query_prefix`."""
        if not self.dense_query_instruction:
            return self
        prefix = f"Instruct: {self.dense_query_instruction}\nQuery: "
        if "dense_query_prefix" in self.model_fields_set and self.dense_query_prefix != prefix:
            raise ValueError("DENSE_QUERY_INSTRUCTION and DENSE_QUERY_PREFIX cannot both be set")
        self.dense_query_prefix = prefix
        return self

    @model_validator(mode="after")
    def _research_mode_bounds(self) -> Settings:
        if not self.research_mode_enabled:
            return self
        if self.request_deadline_s <= 0:
            raise ValueError("RESEARCH_MODE_ENABLED requires REQUEST_DEADLINE_S > 0")
        if self.research_stage_budget_s + self.research_search_overrun_s() >= self.request_deadline_s:
            raise ValueError(
                "RESEARCH_STAGE_BUDGET_S plus one search overrun must be strictly below "
                "REQUEST_DEADLINE_S"
            )
        if self.answer_hit_limit >= self.research_max_packed_excerpts:
            # The first search is never dropped and counts toward the cap, so a full one would end
            # the loop before its first planning call. Restated by scripts/airgap/model_config.py
            # (require_research_mode_starts).
            raise ValueError(
                "RESEARCH_MODE_ENABLED requires ANSWER_HIT_LIMIT below RESEARCH_MAX_PACKED_EXCERPTS"
            )
        return self

    @model_validator(mode="after")
    def _one_way_to_add_text_around_hits(self) -> Settings:
        # Restated by scripts/airgap/model_config.py (require_one_text_around_hits).
        if self.answer_near_tokens and self.answer_window_enabled:
            raise ValueError("ANSWER_NEAR_TOKENS above 0 and ANSWER_WINDOW_ENABLED cannot both be on")
        return self

    def department_key_entries(self) -> list[tuple[str, str]]:
        """(group name, Secret entry) of DEPARTMENT_KEY_GROUPS, in its order."""
        pairs = (pair.rpartition("=") for pair in self.department_key_groups.split(",") if pair)
        return [(group, entry) for group, _, entry in pairs]

    @field_validator("tool_research_deadline_s", mode="wrap")
    @classmethod
    def _tool_research_deadline_ceiling(
        cls, value: object, handler: ValidatorFunctionWrapHandler, info: ValidationInfo
    ) -> float:
        """ADR-0017 D6: the field's own bound (below 300 s, the interim rule) until the paced
        check is recorded (the field above this one); with it, below the route's own ceiling."""
        if info.data.get("tool_research_splunk_paced_check") is True:
            return _TOOL_RESEARCH_DEADLINE_LIFTED.validate_python(value)
        held: float = handler(value)
        return held

    def _listed_tools(self) -> tuple[str, ...]:
        """The operator's tool list for the mode, in order, without duplicates."""
        names = [name.strip() for name in self.tool_research_tools.split(",") if name.strip()]
        return tuple(dict.fromkeys(names))

    def tool_research_tool_names(self) -> tuple[str, ...]:
        """The tools of the mode: the operator's list and, beside a tool of that list and where a key of its own switched
        it on, the reader of programs (ADR-0030), that of Java classes (ADR-0031) and the call map of programs (ADR-0033)."""
        several = self.several_systems()
        reads_programs = self.zowe_mcp_program_reader if several is None else bool(several.programs_read)
        reads_java = self.zowe_mcp_java_reader if several is None else bool(several.java_read)
        maps = self.zowe_mcp_program_reader and self.zowe_mcp_program_map if several is None else bool(several.maps_read)
        added = (*([PROGRAM_TOOL] if reads_programs else []), *([JAVA_TOOL] if reads_java else []), *([MAP_TOOL] if maps else []))
        listed = self._listed_tools()
        return (*listed, *(added if listed and self.zowe_mcp_enabled and self.tool_research_enabled else ()))

    def site_tool_authors(self) -> frozenset[str]:
        """The Open WebUI groups whose members may try a draft of a site's tool. None where there is no runner."""
        return frozenset(name.strip() for name in self.site_tool_author_groups.split(",") if name.strip() and self.site_tools_url)

    def tool_groups(self, source: str) -> frozenset[str]:
        """The Open WebUI groups that may use a live source (zos, splunk, gitlab), or the site's own tools (site)."""
        raw: str = getattr(self, f"{source}_tool_groups")
        return frozenset(name.strip() for name in raw.split(",") if name.strip())

    def zos_names_unlisted(self, kind: str = "") -> bool:
        """Whether the bridge has no list for `kind` (datasets or jobs), or for any kind."""
        kinds = {name.strip() for name in self.zowe_mcp_security_product_decides.split(",")} - {""}
        return kind in kinds if kind else bool(kinds)

    @model_validator(mode="after")
    def _tool_research_bounds(self) -> Settings:
        """ADR-0017 D2, D10: a tool needs the mode and its source; the stage budget and the
        answer reserve must fit inside the mode's operation deadline (D6), which is the
        request deadline while TOOL_RESEARCH_DEADLINE_S is unset. No tool's own timeout is
        counted: at run time no wait of the stage outlasts the answer reserve
        (answer_tools.time_before_reserve), so a slow call is cut and stated instead."""
        names = self._listed_tools()
        if any(name not in TOOL_RESEARCH_TOOL_SOURCES for name in names):
            raise ValueError("TOOL_RESEARCH_TOOLS names a tool this build does not offer")
        if any(name not in TOOL_RESEARCH_QUALIFIED_TOOLS for name in names):
            raise ValueError(
                "TOOL_RESEARCH_TOOLS names a tool with no scenarios in the site qualification "
                "command (ADR-0017 D8, D10): it cannot be listed"
            )
        if names and not self.tool_research_enabled:
            raise ValueError("TOOL_RESEARCH_TOOLS requires TOOL_RESEARCH_ENABLED")
        if self.site_tools_url and not (self.tool_research_enabled and re.fullmatch(r"https?://[a-z0-9.-]+(?::[0-9]{1,5})?", self.site_tools_url)):
            raise ValueError("SITE_TOOLS_URL takes the form http://NAME:PORT and requires TOOL_RESEARCH_ENABLED")
        if not self.answer_observation_evidence_enabled and "tool_research_without_excerpts_enabled" not in self.model_fields_set:
            self.tool_research_without_excerpts_enabled = False
        if self.tool_research_without_excerpts_enabled and not self.answer_observation_evidence_enabled:
            # The registry's needs_message, word for word: an answer from live observations
            # alone needs the evidence key's wording (ADR-0017 D1 as proposed 2026-12-16).
            raise ValueError(
                "TOOL_RESEARCH_WITHOUT_EXCERPTS_ENABLED=true needs ANSWER_OBSERVATION_EVIDENCE_ENABLED=true"
            )
        if not self.tool_research_enabled:
            return self
        # Each guard is its source's, so it holds for every tool of that source (ADR-0017 D3, D4).
        sources = {TOOL_RESEARCH_TOOL_SOURCES[name] for name in names}
        if "zos" in sources and not self.zowe_mcp_enabled:
            raise ValueError(f"the {listed(ZOS_TOOLS)} tools require ZOWE_MCP_ENABLED")
        if not set(FILE_TOOLS).isdisjoint(names) and not self.zos_names_unlisted("datasets"):
            raise ValueError(f"the {listed(FILE_TOOLS)} tools require ZOWE_MCP_SECURITY_PRODUCT_DECIDES to name datasets: no list names a z/OS UNIX path")
        if "splunk" in sources and not (
            (self.tool_research_splunk_url or "").startswith(("http://", "https://"))
            and re.fullmatch(r"[A-Za-z0-9_-]{32,}", (self.tool_research_splunk_secret or "").strip())
        ):
            raise ValueError(
                "the splunk_search tool requires TOOL_RESEARCH_SPLUNK_URL and "
                "TOOL_RESEARCH_SPLUNK_SECRET (32+ of A-Za-z0-9_-)"
            )
        if "gitlab" in sources and not (
            (self.tool_research_gitlab_url or "").startswith(("http://", "https://"))
            and re.fullmatch(r"[A-Za-z0-9_-]{32,}", (self.tool_research_gitlab_secret or "").strip())
        ):
            raise ValueError(
                f"the {listed(of('gitlab'))} tools require TOOL_RESEARCH_GITLAB_URL and "
                "TOOL_RESEARCH_GITLAB_SECRET (32+ of A-Za-z0-9_-)"
            )
        operation_deadline = self.tool_research_deadline_s or self.request_deadline_s
        if "splunk" in sources and not (
            self.tool_research_splunk_paced_check and operation_deadline > TOOL_RESEARCH_DEADLINE_CEILING_S
        ):
            raise ValueError(
                "the splunk_search tool requires TOOL_RESEARCH_SPLUNK_PACED_CHECK=true and an operation "
                "deadline above 300 s (TOOL_RESEARCH_DEADLINE_S, else REQUEST_DEADLINE_S), below the route "
                "timeout (ADR-0017 D6, D10 step 5): no Splunk tool is offered before the paced check and an "
                "approved operation deadline"
            )
        if self.request_deadline_s <= 0:
            raise ValueError("TOOL_RESEARCH_ENABLED requires REQUEST_DEADLINE_S > 0")
        needed = self.tool_research_stage_budget_s + self.tool_research_answer_reserve_s
        if self.tool_research_deadline_s > 0:
            if needed >= self.tool_research_deadline_s:
                raise ValueError(
                    "TOOL_RESEARCH_STAGE_BUDGET_S plus TOOL_RESEARCH_ANSWER_RESERVE_S must be "
                    "strictly below TOOL_RESEARCH_DEADLINE_S"
                )
            return self
        if needed >= self.request_deadline_s:
            raise ValueError(
                "TOOL_RESEARCH_STAGE_BUDGET_S plus TOOL_RESEARCH_ANSWER_RESERVE_S must be "
                "strictly below REQUEST_DEADLINE_S"
            )
        return self

    @model_validator(mode="after")
    def _efforts_match_served_template(self) -> Settings:
        """One owner for the served effort domain; messages name fields, not values."""
        efforts = self.reasoning_efforts()
        for name in ("llm_reasoning_effort_simple", "llm_reasoning_effort_complex",
                     "llm_reasoning_effort_quick", "llm_reasoning_effort_thorough"):
            if getattr(self, name) not in (*efforts, "lowest", "highest"):
                raise ValueError(f"{name.upper()} must be one of LLM_REASONING_EFFORTS")
        if self.tool_research_plan_effort != "lowest":
            # Restated by scripts/airgap/model_config.py (require_plan_effort_sent), word for word.
            if self.tool_research_plan_effort not in efforts:
                raise ValueError("TOOL_RESEARCH_PLAN_EFFORT must be one of LLM_REASONING_EFFORTS or lowest")
            if self.llm_effort_transport == "none":
                raise ValueError(
                    "TOOL_RESEARCH_PLAN_EFFORT other than lowest needs LLM_EFFORT_TRANSPORT top_level or "
                    "chat_template: with none no effort is sent"
                )
        return self

    def tool_research_plan_effort_resolved(self) -> ReasoningEffort | None:
        """The one effort of the tool loop's planning calls, their prompt-fit count and their
        retry cap: the lowest offered unless TOOL_RESEARCH_PLAN_EFFORT names a listed one."""
        if self.tool_research_plan_effort == "lowest":
            return self.lowest_effort()
        return cast(ReasoningEffort, self.tool_research_plan_effort)

    @model_validator(mode="after")
    def _image_types_are_known(self) -> Settings:
        self.chat_image_type_set()
        return self

    def chat_image_type_set(self) -> frozenset[str]:
        """Accepted image types; refuses unknown, duplicate or empty lists."""
        parts = [part.strip() for part in self.chat_image_types.split(",")]
        if (not parts or any(p not in CHAT_IMAGE_TYPES for p in parts)
                or len(set(parts)) != len(parts)):
            raise ValueError("CHAT_IMAGE_TYPES must list distinct types from png, jpeg, webp, gif")
        return frozenset(parts)

    @model_validator(mode="after")
    def _model_request_args_are_valid(self) -> Settings:
        """Fail closed at startup; messages name fields, not supplied values."""
        self.model_request_args()
        return self

    def model_request_args(self) -> ModelRequestArgs:
        """Extra body and effort transport shared by the chat-body builder and tokenizer."""
        return ModelRequestArgs(
            extra_body=parse_body_fields(self.llm_extra_body, name="LLM_EXTRA_BODY"),
            effort_transport=self.llm_effort_transport,
        )

    def reasoning_efforts(self) -> tuple[ReasoningEffort, ...]:
        """Declared efforts in vocabulary order; refuses unknown, duplicate or empty entries."""
        parts = [part.strip() for part in self.llm_reasoning_efforts.split(",")]
        if not parts or any(part not in REASONING_EFFORTS for part in parts) or len(set(parts)) != len(parts):
            raise ValueError("LLM_REASONING_EFFORTS must list distinct low/medium/high/xhigh values")
        return tuple(effort for effort in REASONING_EFFORTS if effort in parts)

    def lowest_effort(self) -> ReasoningEffort:
        """The effort of every auxiliary call: the lowest one listed, whatever a depth maps to."""
        return self.reasoning_efforts()[0]

    def reasoning_depth_effort(self, depth: ReasoningDepth) -> ReasoningEffort | None:
        """The effort of a request's answer depth; standard: None (path default)."""
        return cast("ReasoningEffort | None", depth_effort(
            depth, self.reasoning_efforts(), self.llm_reasoning_effort_quick, self.llm_reasoning_effort_thorough))

    def offers_mode(self, name: Literal["research", "coding"]) -> bool:
        """Whether this model answers in a mode the site has on: LLM_MODES only narrows."""
        return not self.llm_modes or name in self.llm_modes.split(",")

    def offers_tool(self, name: str) -> bool:
        """Whether this model may use a tool the site allows: LLM_TOOLS only narrows. A model that may read data
        sets may read programs and Java classes, which no list names."""
        return not self.llm_tools or ("dataset_read" if name in (PROGRAM_TOOL, JAVA_TOOL, MAP_TOOL) else name) in self.llm_tools.split(",")

    def site_map(self) -> SiteMap | None:
        """The site map (rosetta/site_map.py), None without one."""
        return _site_map_of(self.tool_research_site_map) if self.tool_research_site_map else None

    def several_systems(self) -> ZosSystems | None:
        """The site's z/OS systems and their connectors, None with one bridge."""
        return _systems_of(self.zos_systems) if self.zos_systems else None

    @field_validator("zowe_mcp_spool_dds")
    @classmethod
    def _spool_dds(cls, value: str) -> str:
        spool_dds(value)
        return value

    @field_validator("zos_systems")
    @classmethod
    def _zos_systems(cls, value: str) -> str:
        if value:
            try:
                load_zos_systems(value)
            except (ValueError, RecursionError):
                raise ValueError("ZOS_SYSTEMS is not the list the deployment renders") from None
        return value

    @field_validator("manual_access")
    @classmethod
    def _manual_access(cls, value: str) -> str:
        """Empty, or the JSON manual_access_file.py printed on the bastion, by the same rules."""
        if value:
            try:
                load_manual_access(value)
            except (ValueError, RecursionError):
                raise ValueError("MANUAL_ACCESS is not the list the deployment renders") from None
        return value

    @field_validator("tool_research_site_map")
    @classmethod
    def _site_map(cls, value: str) -> str:
        """Empty, or the JSON site_map.py printed on the bastion, by the same rules."""
        if value:
            try:
                load_site_map(value)
            except (ValueError, RecursionError):
                raise ValueError("TOOL_RESEARCH_SITE_MAP is not a site map it takes") from None
        return value

    @field_validator("tool_research_listed_libraries", "tool_research_listed_datasets")
    @classmethod
    def _listed_names(cls, value: str, info: ValidationInfo) -> str:
        """Empty, or exact names of the bridge's grammar, comma-separated; only the second list
        may name a member. They reach a prompt, so nothing else does."""
        for name in value.split(",") if value else ():
            match = MVS_NAME_RE.fullmatch(name)
            if match is None or len(match.group(1)) > MVS_DSN_MAX or (
                    match.group(2) and info.field_name == "tool_research_listed_libraries"):
                raise ValueError(f"{str(info.field_name).upper()} is not a list of names it takes")
        return value

    @field_validator("read_whole_libraries", "read_whole_companions")
    @classmethod
    def _read_whole_names(cls, value: str, info: ValidationInfo) -> str:
        """Empty, or the comma-separated names its grammar takes (READ_WHOLE_NAME_RULES)."""
        pattern, _ = READ_WHOLE_NAME_RULES[str(info.field_name)]
        if value and (not pattern.fullmatch(value) or any(
                len(name.partition("(")[0]) > READ_WHOLE_DOC_ID_MAX_CHARS for name in value.split(","))):
            raise ValueError(f"{str(info.field_name).upper()} is not a list of names it takes")
        return value

    bm25_model: str = "Qdrant/bm25"
    bm25_cache_dir: str | None = None
    # Test-pinned to bm25-weights.sha256; changing it alters every sparse vector.
    bm25_weights_revision: str = "22b8d2af71a76161e18dd432d2cee0eefa66e412"

    # Cross-encoder reranker; default off.
    rerank_enabled: bool = False
    rerank_model: str = "BAAI/bge-reranker-v2-m3"
    rerank_base_url: str | None = None
    # Gateway virtual key for the rerank endpoint. Unset keeps keyless shape.
    rerank_api_key: str | None = None
    # Scoring leg tried first (/v1/score or /v1/rerank); the other is the fallback.
    rerank_endpoint_order: Literal["score_first", "rerank_first"] = "score_first"
    # At most what pool capture and replay can score (scripts/capture_pool.py CE_DEPTH_MAX).
    rerank_candidates: int = Field(default=50, ge=10, le=300)
    # A question that names an identifier reaches the reranker too; a trap question never does.
    rerank_identifiers_enabled: bool = False
    rerank_batch_size: int = Field(default=32, ge=1, le=128)
    rerank_timeout_s: float = Field(default=5.0, ge=0.5, le=30.0)
    # Requests of one search in flight at once; 1 sends them one after another.
    rerank_concurrency: int = Field(default=1, ge=1, le=8)
    # The model family's own words around question and passage (retrieve/rerank.py RERANK_PROMPTS);
    # none sends the bare texts, for a model without a prompt or a server that adds it.
    rerank_prompt: Literal["none", "qwen3_reranker", "zerank2"] = "none"
    # Blend of min-max-normalized CE and RRF scores: 1.0 = CE order, 0.0 = RRF order
    # (CE still scores, isolating its signal).
    rerank_fusion_alpha: float = Field(default=1.0, ge=0.0, le=1.0)

    # Zowe MCP live state (ADR-0003); needs ZOWE_MCP_BASE_URL; short dedicated timeouts.
    zowe_mcp_enabled: bool = False
    zowe_mcp_base_url: str | None = None
    zowe_mcp_auth_token: str | None = None
    # Docs Pipe read secret (ADR-0012): reads need it (32+ of A-Za-z0-9_-) plus an audit
    # tag. Never logged.
    zowe_mcp_pipe_secret: str | None = None
    zowe_mcp_timeout_s: float = Field(default=15.0, gt=0.0, le=120.0)
    zowe_mcp_max_bytes: int = Field(default=262144, ge=1000, le=1000000)
    zowe_mcp_dry_run: bool = False
    # The kinds of name the bridge has no list for, as the chart gives them to both (datasets, jobs):
    # the site's security product alone decides, so the bridge counts refused names per audit tag.
    zowe_mcp_security_product_decides: str = ""
    # The DD names of job output that may be read beside the two logs (ADR-0012 D2), as the chart gives them to both.
    zowe_mcp_spool_dds: str = ""
    # Load modules may be read as text (ADR-0030), as the chart gives it to both.
    zowe_mcp_program_reader: bool = False
    # Java classes may be read as text (ADR-0031), as the chart gives it to both.
    zowe_mcp_java_reader: bool = False
    # The call map of a program may be asked for (ADR-0033), without effect while programs are not read.
    zowe_mcp_program_map: bool = False
    # C of a program may be asked for (ADR-0034), without effect while programs are not read.
    zowe_mcp_program_c: bool = False
    # Several z/OS systems (rosetta/zos_systems.py), as the chart renders the site's systems file: one
    # connector for each z/OS service user, which takes the place of the one base URL and token above.
    # Each token is in a variable of its own (Connector.token_variable). Empty: one system. Never logged.
    zos_systems: str = ""
    # Which groups read which manuals (rosetta/manual_access_file.py, ADR-0037), from the site's own file
    # (MANUAL_ACCESS_FILE) as one line of JSON. Empty: every user may read every document. Never logged.
    manual_access: str = ""
    # Goals (ADR-0029). The agent hands each order about one to the worker at this URL, with the token that both hold; without a URL
    # there are none. The other two are read by the worker only: its log, with a file beside it for each later form of the rows
    # (goals/log.py), and the agent's address for the search of the manuals.
    goals_url: str = ""
    goals_token: str | None = None
    goals_store_path: str = "/data/goals.sqlite3"
    goals_search_url: str = ""
    # What a goal reads of a file is kept with it and looked at there (ADR-0029, decision 11; goals/copies.py).
    goals_keep_reads: bool = False
    goals_model: str = Field(default="", pattern=r"^(?:[a-z0-9][a-z0-9-]{0,31})?$")  # the id of the served model that works on goals; empty: the first
    # Of each served model (goals/limits.py): the tokens of its window that a goal may use, 0: all of it up to 262,144; and those at which the
    # conversation is compacted, 0: as late as it can be.
    llm_goal_window_tokens: int = Field(default=0, ge=0, le=1_000_000)
    llm_goal_compact_at_tokens: int = Field(default=0, ge=0, le=900_000)

    # One whole chunk per read, never a prefix (larger is 413); deadline bounds the read.
    evidence_max_bytes: int = Field(default=65536, ge=1024, le=1048576)
    evidence_timeout_s: float = Field(default=10.0, gt=0.0, le=60.0)

    # LLM 1-2 sentence prefix per chunk; enabling changes every dense vector (recreate).
    contextual_embed_enabled: bool = False
    context_llm_base_url: str | None = None
    context_llm_model: str | None = None
    # Contextual-gist gateway key; unset keeps the keyless shape.
    context_llm_api_key: str | None = None
    # Short-call budget: a 1-2 sentence completion, not a reasoning trace.
    context_llm_timeout_s: float = Field(default=30.0, gt=0.0, le=300.0)
    # Fixed so the embed-window budget stays provable (tests/test_embed_budget.py).
    context_max_chars: int = Field(default=500, ge=50, le=2000)
    # None = sibling of the --progress inventory.
    context_cache_path: str | None = None

    def require_dense_dim(self) -> int:
        if self.embed_mode == "hash":
            return HASH_EMBED_DIM
        if not self.dense_dim or self.dense_dim <= 0:
            raise RuntimeError(
                "DENSE_DIM is unset; it must match the vLLM embedding model. "
                "Set it in the environment before talking to Qdrant."
            )
        return self.dense_dim

    def collection_distribution_kwargs(self) -> dict[str, int]:
        """Only explicitly set knobs, so unset keeps the server-default creation."""
        kwargs: dict[str, int] = {}
        if self.qdrant_shard_number is not None:
            kwargs["shard_number"] = self.qdrant_shard_number
        if self.qdrant_replication_factor is not None:
            kwargs["replication_factor"] = self.qdrant_replication_factor
        if self.qdrant_write_consistency_factor is not None:
            kwargs["write_consistency_factor"] = self.qdrant_write_consistency_factor
        return kwargs

    def qdrant_peer_endpoints(self) -> tuple[str, ...]:
        """Comma-split, stripped, empties dropped; duplicates kept so the placement gate refuses."""
        if not self.qdrant_peer_urls:
            return ()
        return tuple(
            part.strip() for part in self.qdrant_peer_urls.split(",") if part.strip()
        )

    def require_embed(self) -> tuple[str, str]:
        if self.embed_mode == "hash":
            raise RuntimeError("require_embed() is vLLM-only; hash mode embeds locally.")
        if not self.embed_base_url or not self.embed_model:
            raise RuntimeError(
                "EMBED_BASE_URL and EMBED_MODEL must be set (owned by the vLLM team)."
            )
        return self.embed_base_url, self.embed_model

    def require_reasoning_model(self) -> str:
        if not self.llm_model_reasoning:
            raise RuntimeError(
                "LLM_MODEL_REASONING is unset; /v1/answer must use the reasoning model."
            )
        return self.llm_model_reasoning

    def require_context_llm(self) -> tuple[str, str]:
        """Contextual ingest's cheap chat endpoint and model, separate from the reasoning model."""
        if not self.context_llm_base_url or not self.context_llm_model:
            raise RuntimeError(
                "CONTEXT_LLM_BASE_URL and CONTEXT_LLM_MODEL must be set when "
                "CONTEXTUAL_EMBED_ENABLED=true."
            )
        return self.context_llm_base_url, self.context_llm_model

    def away_from_default(self) -> list[str]:
        """Every Setting that differs from its default, by environment name in field order,
        for the one start-up log line. A number, a boolean and a word of a closed choice are
        shown as NAME=value; any other value (a text, a URL, a path, a secret) is named
        alone, so no free text reaches the log."""
        shown = []
        for name, field in type(self).model_fields.items():
            value = getattr(self, name)
            if value == field.get_default(call_default_factory=True):
                continue
            closed = get_args(field.annotation) if get_origin(field.annotation) is Literal else ()
            if isinstance(value, bool):
                shown.append(f"{name.upper()}={str(value).lower()}")
            elif isinstance(value, int | float) or (isinstance(value, str) and value in closed):
                shown.append(f"{name.upper()}={value}")
            else:
                shown.append(name.upper())
        return shown


def load_settings() -> Settings:
    return Settings()


#: The Settings of one staging build: ``qdrant_collection`` names its staging collection, never the
#: serving alias or a served collection. Every ingest function that takes Settings and deletes
#: points or a collection takes this type, so mypy refuses the base Settings there.
StagingSettings = NewType("StagingSettings", Settings)
